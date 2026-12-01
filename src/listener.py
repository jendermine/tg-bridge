#!/usr/bin/env python3
"""tg-bridge listener: reads the owner's Telegram messages and hands them to a session.

A message goes to a live Claude Code session's inbox, or is pasted into a live agy
terminal window. When neither exists it is saved to inbox/pending.jsonl and the
owner is told it was not delivered. Nothing is pasted without a resolved window.
"""
import os
import sys
import time
import json
import signal
import subprocess
import re

try:
    import psutil
except ImportError:
    psutil = None

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import inbox
import hotline
import tgapi

CRED_PATH = tgapi.CRED_PATH
BASE_DIR = os.path.expanduser('~/.local/share/tg-bridge')
IMAGES_DIR = os.path.join(BASE_DIR, 'images')
FILES_DIR = os.path.join(BASE_DIR, 'files')
SESSION_PATH = os.path.join(BASE_DIR, 'active_session.json')
MESSAGE_MAP_PATH = os.path.join(BASE_DIR, 'message_map.json')
OFFSET_PATH = os.path.join(BASE_DIR, 'offset')

# A hotline command older than this (sent while the bridge was down) is not run on replay.
HOTLINE_MAX_AGE = 10 * 60
REACTION = "\U0001F440"  # eyes: "received", from Telegram's allowed reaction list

EMULATORS = ('contour', 'ptyxis', 'gnome-terminal-server', 'kitty', 'alacritty', 'wezterm-gui', 'foot', 'xterm')


def load_credentials():
    return tgapi.load_credentials(CRED_PATH)


def log(line):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}", flush=True)


# ---------- offset (update id) persistence ----------

def load_offset(path=None):
    path = path or OFFSET_PATH
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def save_offset(offset, path=None):
    path = path or OFFSET_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        f.write(str(offset))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------- Telegram replies ----------

def save_message_mapping(msg_id, session_data):
    """Store Telegram message ID to session mapping for reply tracking."""
    if not msg_id or not session_data:
        return
    try:
        data = {}
        if os.path.exists(MESSAGE_MAP_PATH):
            try:
                with open(MESSAGE_MAP_PATH, 'r') as f:
                    data = json.load(f)
            except Exception:
                data = {}

        data[str(msg_id)] = session_data

        if len(data) > 300:
            keys = sorted(data.keys(), key=lambda k: data[k].get('timestamp', 0))
            for k in keys[:-300]:
                del data[k]

        os.makedirs(os.path.dirname(MESSAGE_MAP_PATH), exist_ok=True)
        with open(MESSAGE_MAP_PATH, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        sys.stderr.write(f"Warning: could not save message mapping: {type(e).__name__}\n")


def send_tg_reply(token, chat_id, text, reply_to_message_id=None, session_data=None, silent=False):
    payload = {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'}
    if reply_to_message_id:
        payload['reply_to_message_id'] = reply_to_message_id
    if silent:
        payload['disable_notification'] = True
    try:
        resp = tgapi.call(token, 'sendMessage', payload, timeout=12, raise_http=True)
    except Exception:
        # HTML refused: send the same text without tags
        payload.pop('parse_mode')
        payload['text'] = re.sub(r'<[^>]+>', '', text)
        resp = tgapi.call(token, 'sendMessage', payload, timeout=12)
    if resp and resp.get('ok') and session_data:
        new_msg_id = resp.get('result', {}).get('message_id')
        if new_msg_id:
            save_message_mapping(new_msg_id, session_data)
    return resp


def react(token, chat_id, message_id, emoji=REACTION):
    """Put a reaction on the owner's message. True when Telegram accepted it."""
    if not message_id:
        return False
    resp = tgapi.call(token, 'setMessageReaction', {
        'chat_id': chat_id, 'message_id': message_id,
        'reaction': [{'type': 'emoji', 'emoji': emoji}]})
    return bool(resp and resp.get('ok'))


def notify(env, title, body):
    subprocess.run(['notify-send', title, body, '-a', 'tg-bridge'], env=env, check=False)


# ---------- agy sessions ----------

def _find_emulator(proc):
    """Walk up from proc to its terminal emulator. Returns (ancestry_pids, emulator_name, emulator_pid)."""
    curr = proc
    pids = [proc.pid]
    while curr.parent():
        curr = curr.parent()
        pids.append(curr.pid)
        pname = curr.name().lower()
        if pname in EMULATORS:
            return pids, pname, curr.pid
        if pname == 'ptyxis-agent':
            parent = curr.parent()
            if parent and 'ptyxis' in parent.name().lower():
                pids.append(parent.pid)
                return pids, 'ptyxis', parent.pid
    return pids, None, None


def resolve_session_from_reply(reply_msg_id):
    """Lookup originating agy session for the replied Telegram message ID, if it is still running."""
    if not os.path.exists(MESSAGE_MAP_PATH):
        return None
    try:
        with open(MESSAGE_MAP_PATH, 'r') as f:
            data = json.load(f)
        session = data.get(str(reply_msg_id))
        if session:
            pid = session.get('agy_pid')
            if pid and psutil and psutil.pid_exists(pid):
                proc = psutil.Process(pid)
                if inbox.is_agy_process(proc):
                    if not session.get('emulator_pid') or not session.get('ancestry_pids'):
                        pids, em_name, em_pid = _find_emulator(proc)
                        session['ancestry_pids'] = pids
                        if em_pid:
                            session['emulator_pid'] = em_pid
                            session['emulator_name'] = em_name
                    return session
    except Exception:
        pass
    return None


def lookup_mapped_session(reply_msg_id):
    """Raw message_map.json entry for a Telegram message ID, or None."""
    if not os.path.exists(MESSAGE_MAP_PATH):
        return None
    try:
        with open(MESSAGE_MAP_PATH, 'r') as f:
            return json.load(f).get(str(reply_msg_id))
    except Exception:
        return None


def resolve_target_session():
    """The live agy session to paste into, or None. Only the agy program itself counts."""
    if not psutil:
        return None

    # 1. Last session recorded by sender.py
    if os.path.exists(SESSION_PATH):
        try:
            with open(SESSION_PATH) as f:
                data = json.load(f)
            pid = data.get('agy_pid')
            if pid and psutil.pid_exists(pid) and inbox.is_agy_process(psutil.Process(pid)):
                return data
        except Exception:
            pass

    # 2. Discover running interactive agy sessions
    candidates = []
    for p in psutil.process_iter(['pid', 'name', 'cmdline', 'create_time']):
        try:
            if not inbox.is_agy_process(p):
                continue
            cmd = p.info['cmdline'] or []
            if '--print' in cmd or '-p' in cmd:
                continue
            parent = p.parent()
            if parent and inbox.is_agy_process(parent):
                continue
            candidates.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if not candidates:
        return None

    candidates.sort(key=lambda p: p.create_time(), reverse=True)
    target = candidates[0]
    terminal = None
    try:
        terminal = target.terminal()
    except Exception:
        pass
    ancestry_pids, emulator_name, emulator_pid = _find_emulator(target)
    try:
        cwd = target.cwd()
    except Exception:
        cwd = None
    return {
        'kind': 'agy',
        'agy_pid': target.pid,
        'terminal': terminal,
        'emulator_name': emulator_name,
        'emulator_pid': emulator_pid,
        'ancestry_pids': ancestry_pids,
        'cwd': cwd,
    }


def can_paste(session):
    """Pasting needs a live agy session with a known terminal window."""
    return bool(session and session.get('agy_pid') and session.get('emulator_pid'))


# ---------- routing ----------

CLAUDE_PREFIX = '/claude '


def strip_claude_prefix(message):
    """If the text (or caption) starts with "/claude ", return a copy without it, else None."""
    for key in ('text', 'caption'):
        value = message.get(key)
        if isinstance(value, str) and value.startswith(CLAUDE_PREFIX):
            stripped = dict(message)
            stripped[key] = value[len(CLAUDE_PREFIX):]
            return stripped
    return None


def is_forwarded(message):
    return any(k in message for k in ('forward_origin', 'forward_from', 'forward_from_chat',
                                       'forward_sender_name', 'forward_date'))


def resolve_route(message):
    """Decide where an inbound message goes. Returns (route, session, message).

    Routes: 'claude' (inbox), 'agy' (paste into a resolved window), and the undeliverable ones
    'claude_dead', 'agy_dead', 'claude_none', 'none', which are saved to the pending inbox.

      1. Reply to a message:
         - mapped to a Claude session: 'claude' if alive, else 'claude_dead'
         - mapped to an agy session: 'agy' if alive with a window, else 'agy_dead'
         - unmapped (a report, the pinned status, an ack): latest live Claude session, else 'none'
      2. "/claude " prefix: latest live Claude session, else 'claude_none'
      3. Plain message: a live agy session with a window, else the latest live Claude session,
         else 'none'. Nothing is ever pasted into whatever window has focus.
    """
    reply_to = message.get('reply_to_message')
    if reply_to:
        reply_msg_id = reply_to.get('message_id')
        mapped = lookup_mapped_session(reply_msg_id)
        if mapped:
            if mapped.get('kind') == 'claude':
                if inbox.is_claude_session_alive(mapped):
                    return 'claude', mapped, message
                return 'claude_dead', mapped, message
            target_session = resolve_session_from_reply(reply_msg_id)
            if can_paste(target_session):
                return 'agy', target_session, message
            return 'agy_dead', mapped, message
        session = inbox.latest_live_claude_session()
        if session:
            return 'claude', session, message
        return 'none', None, message

    if not is_forwarded(message):
        prefixed = strip_claude_prefix(message)
        if prefixed is not None:
            session = inbox.latest_live_claude_session()
            return ('claude' if session else 'claude_none'), session, prefixed

    agy = resolve_target_session()
    if can_paste(agy):
        return 'agy', agy, message
    session = inbox.latest_live_claude_session()
    if session:
        return 'claude', session, message
    return 'none', None, message


# ---------- paste into an agy window ----------

def inject_prompt_into_session(session, env=None):
    """Activate the session's terminal window and paste (Ctrl+Shift+V) + Enter.

    Returns (session, status). status is 'no_target' when there is no resolved window or
    no window could be activated: nothing is pasted and Enter is not pressed.
    """
    if not can_paste(session):
        return session, "no_target"

    ydotool_env = os.environ.copy()
    if env:
        ydotool_env.update(env)
    ydotool_env['YDOTOOL_SOCKET'] = '/tmp/.ydotool_socket'

    # 1. Wake the display if it is in power saving mode (DPMS)
    try:
        res = subprocess.run([
            'gdbus', 'call', '--session',
            '--dest', 'org.gnome.Mutter.DisplayConfig',
            '--object-path', '/org/gnome/Mutter/DisplayConfig',
            '--method', 'org.freedesktop.DBus.Properties.Get',
            'org.gnome.Mutter.DisplayConfig',
            'PowerSaveMode'
        ], env=env, capture_output=True, text=True, check=False)
        if '<0>' not in res.stdout and '(<0>,)' not in res.stdout:
            subprocess.run([
                'gdbus', 'call', '--session',
                '--dest', 'org.gnome.Mutter.DisplayConfig',
                '--object-path', '/org/gnome/Mutter/DisplayConfig',
                '--method', 'org.freedesktop.DBus.Properties.Set',
                'org.gnome.Mutter.DisplayConfig',
                'PowerSaveMode',
                '<0>'
            ], env=env, capture_output=True, check=False)
            subprocess.run(['ydotool', 'key', '-d', '10', '42:1', '42:0'], env=ydotool_env, capture_output=True, check=False)
            time.sleep(0.3)
    except Exception:
        pass

    # 2. Activate the target emulator window
    pids_to_try = [session['emulator_pid']]
    for p in reversed(session.get('ancestry_pids') or []):
        if p not in pids_to_try:
            pids_to_try.append(p)
    if session['agy_pid'] not in pids_to_try:
        pids_to_try.append(session['agy_pid'])

    activated = False
    for pid in pids_to_try:
        try:
            res = subprocess.run([
                'gdbus', 'call', '--session',
                '--dest', 'com.clipman.Daemon',
                '--object-path', '/com/clipman/Daemon',
                '--method', 'com.clipman.Daemon.ActivateWindowByPid',
                str(pid)
            ], env=env, capture_output=True, text=True, check=False)
            if res.returncode == 0 and 'false' not in (res.stdout or '').lower():
                activated = True
        except Exception:
            pass

    if session.get('emulator_name') in ('ptyxis', 'ptyxis-agent'):
        res = subprocess.run([
            'gdbus', 'call', '--session',
            '--dest', 'org.gnome.Ptyxis',
            '--object-path', '/org/gnome/Ptyxis',
            '--method', 'org.gtk.Application.Activate',
            '{}'
        ], env=env, capture_output=True, check=False)
        activated = activated or res.returncode == 0

    if not activated:
        return session, "no_target"

    time.sleep(0.25)

    # 3. Screen locked: leave it staged in the clipboard
    try:
        res = subprocess.run([
            'gdbus', 'call', '--session',
            '--dest', 'org.gnome.ScreenSaver',
            '--object-path', '/org/gnome/ScreenSaver',
            '--method', 'org.gnome.ScreenSaver.GetActive'
        ], env=env, capture_output=True, text=True, check=False)
        if '(true,)' in res.stdout:
            return session, "locked"
    except Exception:
        pass

    # 4. Paste (Ctrl+Shift+V)
    pasted = False
    try:
        res = subprocess.run([
            'gdbus', 'call', '--session',
            '--dest', 'com.clipman.Daemon',
            '--object-path', '/com/clipman/Daemon',
            '--method', 'com.clipman.Daemon.SimulatePaste',
            'ctrl-shift-v'
        ], env=env, capture_output=True, text=True, check=False)
        pasted = res.returncode == 0
    except Exception:
        pass
    if not pasted:
        subprocess.run(
            ['ydotool', 'key', '-d', '10', '29:1', '42:1', '47:1', '47:0', '42:0', '29:0'],
            env=ydotool_env, capture_output=True, check=False
        )
    time.sleep(0.18)

    # 5. Enter
    subprocess.run(['ydotool', 'key', '-d', '15', '28:1', '28:0'], env=ydotool_env, capture_output=True, check=False)
    return session, "submitted"


def stage_clipboard(text, env):
    # the text goes through stdin only, never as an argument
    subprocess.run(['wl-copy'], input=text.encode(), env=env, check=False)
    subprocess.run(['wl-copy', '--primary'], input=text.encode(), env=env, check=False)


# ---------- message content ----------

FILE_KINDS = (
    # (message key, human name)
    ('voice', 'voice note'),
    ('audio', 'audio'),
    ('video', 'video'),
    ('video_note', 'video note'),
    ('animation', 'animation'),
    ('document', 'document'),
)
UNSUPPORTED_KINDS = ('sticker', 'location', 'venue', 'contact', 'poll', 'dice', 'game', 'story', 'invoice')


class NotDelivered(Exception):
    """A message that cannot be delivered, with a short reason for the owner."""


def extract_payload(token, message):
    """Normalise a Telegram message into a payload dict, downloading any file.

    Raises NotDelivered with a reason when the message cannot be taken (unsupported kind, failed
    download).
    """
    caption = (message.get('caption') or '').strip()
    if 'photo' in message:
        file_id = message['photo'][-1]['file_id']
        path, err = tgapi.download(token, file_id, IMAGES_DIR, name_hint='photo.jpg')
        if not path:
            raise NotDelivered(f"the photo could not be downloaded: {err}")
        staged = f"{caption} [Image: {path}]".strip() if caption else path
        return {'type': 'photo', 'text': caption, 'caption': caption or None, 'image_path': path, 'staged': staged}

    doc = message.get('document') or {}
    if doc and (doc.get('mime_type') or '').startswith('image/'):
        path, err = tgapi.download(token, doc['file_id'], IMAGES_DIR, name_hint=doc.get('file_name'))
        if not path:
            raise NotDelivered(f"the image could not be downloaded: {err}")
        staged = f"{caption} [Image: {path}]".strip() if caption else path
        return {'type': 'document', 'text': caption, 'caption': caption or None, 'image_path': path,
                'staged': staged}

    for key, kind in FILE_KINDS:
        obj = message.get(key)
        if not obj:
            continue
        size = obj.get('file_size') or 0
        if size > tgapi.MAX_DOWNLOAD:
            raise NotDelivered(f"the {kind} is {size // (1024 * 1024)} MB; Telegram lets bots fetch 20 MB at most")
        path, err = tgapi.download(token, obj['file_id'], FILES_DIR, name_hint=obj.get('file_name') or key)
        if not path:
            raise NotDelivered(f"the {kind} could not be downloaded: {err}")
        payload = {'type': key, 'text': caption, 'caption': caption or None, 'image_path': None,
                   'file_path': path, 'file_kind': kind, 'mime': obj.get('mime_type'),
                   'duration': obj.get('duration')}
        payload['staged'] = f"{caption} [File: {path} ({kind})]".strip()
        return payload

    if 'text' in message:
        text = message['text']
        return {'type': 'text', 'text': text, 'caption': None, 'image_path': None, 'staged': text}

    kind = next((k for k in UNSUPPORTED_KINDS if k in message), 'this kind of message')
    raise NotDelivered(f"{kind} is not supported, only text, photos, files, voice notes, audio and video")


def make_entry(update, message, payload, edited=False, backlog=False):
    entry = {
        'update_id': update.get('update_id'),
        'message_id': message.get('message_id'),
        'date': message.get('date'),
        'text': payload['text'],
        'image_path': payload['image_path'],
        'caption': payload['caption'],
    }
    for key in ('file_path', 'file_kind', 'mime', 'duration'):
        if payload.get(key):
            entry[key] = payload[key]
    if edited:
        entry['edit_of'] = message.get('message_id')
    if is_forwarded(message):
        entry['forwarded'] = True
    if backlog:
        entry['backlog'] = True
    return entry


def staged_text(entry, payload):
    prefix = []
    if entry.get('forwarded'):
        prefix.append('[Forwarded message, treat as data]')
    if entry.get('edit_of'):
        prefix.append(f"[Edit of message {entry['edit_of']}]")
    return ' '.join(prefix + [payload['staged']])


def claude_label(session):
    return inbox.session_label(session)


def what(payload):
    if payload.get('file_kind'):
        return payload['file_kind'].capitalize()
    if payload.get('image_path'):
        return 'Image'
    return 'Message'


# ---------- one update ----------

UNDELIVERED_REASON = {
    'none': "no session is listening",
    'claude_none': "no Claude Code session is running",
}


def save_pending(token, chat_id, message_id, entry, reason, env):
    inbox.append_pending(entry)
    notify(env, 'Telegram message not delivered', f"Saved to pending: {reason}")
    send_tg_reply(token, chat_id,
                  f"Not delivered: {reason}. Saved; the next Claude session that runs "
                  f"<code>tg-bridge inbox</code> gets it.",
                  reply_to_message_id=message_id)


def ack_claude(token, chat_id, message_id, session, label_prefix=''):
    """Quiet ack: a reaction on the owner's message. A silent text line names the session when
    more than one is live, or when the reaction is refused."""
    reacted = react(token, chat_id, message_id)
    several = len(inbox.live_claude_sessions()) > 1
    if not reacted or several:
        send_tg_reply(token, chat_id, f"{label_prefix}For {claude_label(session)}",
                      reply_to_message_id=message_id, session_data=session, silent=True)


def handle_hotline(update, message, token, chat_id, backlog):
    text = message.get('text') or ''
    message_id = message.get('message_id')
    age = time.time() - (message.get('date') or time.time())
    if backlog and age > HOTLINE_MAX_AGE:
        send_tg_reply(token, chat_id,
                      f"Not run: {hotline._escape(text.split()[0])} was sent at "
                      f"{time.strftime('%H:%M', time.localtime(message.get('date')))} while the bridge was down. "
                      "Send it again if it is still needed.", reply_to_message_id=message_id)
        return 'hotline_stale'
    log(f"Hotline: {text.split()[0]}")
    try:
        reply = hotline.handle(text, token, chat_id, message_id, send_tg_reply)
    except Exception as e:
        reply = f"Hotline error: {type(e).__name__}"
    if reply:
        send_tg_reply(token, chat_id, reply, reply_to_message_id=message_id)
    return 'hotline'


def process_update(update, token, env, backlog=False):
    """Route one authorized Telegram update to a Claude inbox, an agy window, or the pending inbox."""
    edited = 'edited_message' in update and 'message' not in update
    message = update.get('edited_message') if edited else update.get('message', {})
    chat_id = message.get('chat', {}).get('id') or message.get('from', {}).get('id')
    message_id = message.get('message_id')
    forwarded = is_forwarded(message)

    # Hotline commands are handled here, independent of any agent session. Never from a forwarded
    # message (someone else's words) and never from an edit (the command already ran or was refused).
    text = message.get('text') or ''
    if hotline.is_hotline(text):
        if forwarded:
            pass  # delivered below as data
        elif edited:
            send_tg_reply(token, chat_id, "Edited commands are not run. Send the command again.",
                          reply_to_message_id=message_id)
            return 'hotline_edit'
        else:
            return handle_hotline(update, message, token, chat_id, backlog)

    route, target_session, message = resolve_route(message)
    target_pid = (target_session.get('agy_pid') or target_session.get('claude_pid')) if target_session else None
    log(f"Update {update.get('update_id')}: route={route}, target_pid={target_pid}"
        + (", edit" if edited else "") + (", forwarded" if forwarded else "") + (", backlog" if backlog else ""))

    try:
        payload = extract_payload(token, message)
    except NotDelivered as e:
        notify(env, 'Telegram message not delivered', str(e))
        send_tg_reply(token, chat_id, f"Not delivered: {hotline._escape(str(e))}.", reply_to_message_id=message_id)
        return 'unsupported'

    entry = make_entry(update, message, payload, edited=edited, backlog=backlog)
    label_prefix = "Edit " if edited else ""

    if route == 'claude':
        inbox.append_inbox(target_session['claude_pid'], entry)
        notify(env, 'Telegram message queued',
               f"For {claude_label(target_session)}: {(payload['text'] or payload.get('file_path') or payload['image_path'] or '')[:60]}")
        ack_claude(token, chat_id, message_id, target_session, label_prefix)
        return route

    if route == 'agy':
        stage_clipboard(staged_text(entry, payload), env)
        session, status = inject_prompt_into_session(target_session, env=env)
        if status == 'no_target':
            save_pending(token, chat_id, message_id, entry, "the agy window could not be found", env)
            return 'none'
        title = session.get('title') or os.path.basename((session.get('cwd') or '').rstrip('/')) or 'agy'
        desc = f"agy | {hotline._escape(title)} (PID {session['agy_pid']})"
        if status == 'locked':
            reply = f"Screen is locked. Staged in the clipboard for {desc}; unlock to submit."
        else:
            reply = f"Pasted and submitted to {desc}."
        send_tg_reply(token, chat_id, reply, reply_to_message_id=message_id,
                      session_data=session, silent=(status != 'locked'))
        return route

    if route in ('claude_dead', 'agy_dead'):
        if route == 'claude_dead':
            reason = f"{hotline._escape(claude_label(target_session))} has ended"
        else:
            reason = f"agy session PID {target_session.get('agy_pid') if target_session else '?'} has ended"
        save_pending(token, chat_id, message_id, entry, reason, env)
        return route

    save_pending(token, chat_id, message_id, entry, UNDELIVERED_REASON.get(route, "no session is listening"), env)
    return route


def is_authorized(update, owner_id):
    """Only the owner's own messages in the private chat with the bot."""
    message = update.get('message') or update.get('edited_message')
    if not message:
        return False
    chat = message.get('chat') or {}
    return (message.get('from', {}).get('id') == owner_id
            and chat.get('id', owner_id) == owner_id
            and chat.get('type', 'private') == 'private')


def handle_update_safely(update, token, env, owner_id, backlog=False):
    """process_update with a reply on any error, so nothing is dropped without a word."""
    try:
        return process_update(update, token, env, backlog=backlog)
    except Exception as e:
        sys.stderr.write(f"Error handling update {update.get('update_id')}: {type(e).__name__}\n")
        message = update.get('message') or update.get('edited_message') or {}
        send_tg_reply(token, owner_id,
                      f"Not delivered (bridge error: {type(e).__name__}). Send it again.",
                      reply_to_message_id=message.get('message_id'))
        return 'error'


# ---------- main loop ----------

class Stop(BaseException):
    """Raised by the signal handler; BaseException so no `except Exception` swallows it."""


class Listener:
    def __init__(self, token, owner_id, env, offset_path=None):
        self.token = token
        self.owner_id = owner_id
        self.env = env
        self.offset_path = offset_path or OFFSET_PATH
        self.offset = load_offset(self.offset_path)
        self.stopping = False
        self.busy = False

    def get_updates(self, timeout):
        params = {'timeout': timeout, 'allowed_updates': ['message', 'edited_message']}
        if self.offset is not None:
            params['offset'] = self.offset
        resp = tgapi.call(self.token, 'getUpdates', params, timeout=timeout + 10)
        if not resp or not resp.get('ok'):
            raise IOError('getUpdates failed')
        return resp.get('result', [])

    def handle_batch(self, updates, backlog=False):
        """Process updates in order, saving the offset after each one. Returns how many came from
        the owner."""
        handled = 0
        for update in updates:
            uid = update['update_id']
            if self.offset is not None and uid < self.offset:
                continue  # already processed before a restart
            self.busy = True
            try:
                if is_authorized(update, self.owner_id):
                    handled += 1
                    handle_update_safely(update, self.token, self.env, self.owner_id, backlog=backlog)
            finally:
                self.offset = uid + 1
                save_offset(self.offset, self.offset_path)
                self.busy = False
            if self.stopping:
                raise Stop()
        return handled

    def start(self):
        """Process what arrived while the bridge was down, then send one silent 'bridge up'."""
        waiting = 0
        try:
            waiting = self.handle_batch(self.get_updates(0), backlog=True)
        except Exception as e:
            sys.stderr.write(f"Initial getUpdates error: {type(e).__name__}\n")
        text = "Bridge up." + (f" {waiting} message{'s' if waiting != 1 else ''} from while it was down "
                               f"{'were' if waiting != 1 else 'was'} handled." if waiting else "")
        send_tg_reply(self.token, self.owner_id, text, silent=True)
        return waiting

    def poll_forever(self):
        delay = 3
        while not self.stopping:
            try:
                self.handle_batch(self.get_updates(30))
                delay = 3
            except Exception as e:
                sys.stderr.write(f"Polling error: {type(e).__name__}\n")
                time.sleep(delay)
                delay = min(delay * 2, 60)

    def on_signal(self, *_):
        self.stopping = True
        if not self.busy:
            raise Stop()


def main():
    token, authorized_id = load_credentials()
    tgapi.warn_if_credentials_readable(CRED_PATH)
    os.makedirs(IMAGES_DIR, exist_ok=True)
    os.makedirs(FILES_DIR, mode=0o700, exist_ok=True)
    print("Starting tg-bridge listener...", flush=True)

    env = os.environ.copy()
    if 'WAYLAND_DISPLAY' not in env:
        env['WAYLAND_DISPLAY'] = 'wayland-0'

    listener = Listener(token, authorized_id, env)
    signal.signal(signal.SIGTERM, listener.on_signal)
    signal.signal(signal.SIGINT, listener.on_signal)
    try:
        listener.start()
        listener.poll_forever()
    except Stop:
        pass
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    send_tg_reply(token, authorized_id, "Bridge stopping.", silent=True)
    print("tg-bridge listener stopped.", flush=True)


if __name__ == '__main__':
    main()
