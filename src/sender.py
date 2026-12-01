#!/usr/bin/env python3
import os
import sys
import re
import html
import subprocess
import urllib.request
import urllib.parse
import json
import time
import argparse
import sqlite3

try:
    import psutil
except ImportError:
    psutil = None

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import inbox

CRED_PATH = os.path.expanduser('~/Documents/tg.txt')
BASE_DIR = os.path.expanduser('~/.local/share/tg-bridge')
SESSION_PATH = os.path.join(BASE_DIR, 'active_session.json')
MESSAGE_MAP_PATH = os.path.join(BASE_DIR, 'message_map.json')

def load_credentials():
    if not os.path.exists(CRED_PATH):
        sys.stderr.write(f"Credentials file {CRED_PATH} not found.\n")
        sys.exit(1)
    with open(CRED_PATH, 'r') as f:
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

def get_agy_conv_info(pid, cwd=None):
    """Extract conversation ID and title from agy open file descriptors and summaries db."""
    conv_id = None
    title = None
    agent = None

    if pid:
        fd_dir = f'/proc/{pid}/fd'
        if os.path.exists(fd_dir):
            for entry in os.listdir(fd_dir):
                try:
                    target = os.readlink(os.path.join(fd_dir, entry))
                    if '/conversations/' in target and target.endswith('.db'):
                        conv_id = os.path.basename(target).replace('.db', '')
                        break
                except Exception:
                    continue

    if conv_id:
        db_path = os.path.expanduser('~/.gemini/antigravity-cli/conversation_summaries.db')
        if os.path.exists(db_path):
            try:
                conn = sqlite3.connect(db_path)
                cur = conn.cursor()
                cur.execute('SELECT title, agent_name FROM conversation_summaries WHERE conversation_id = ?', (conv_id,))
                row = cur.fetchone()
                if row:
                    t, a = row
                    if t:
                        title = t.strip()
                    if a:
                        agent = a.strip()
                conn.close()
            except Exception:
                pass

    if not title:
        title = os.path.basename(cwd) if cwd else 'Antigravity'
    if not agent:
        agent = 'Antigravity'

    return {'conv_id': conv_id, 'title': title, 'agent': agent}

def record_active_session(agent_override=None, title_override=None):
    """Identify the agent session running this command and record it.

    agy sessions go to active_session.json (agy-only). Claude Code sessions go
    to active_session_claude.json and never touch the agy state.
    """
    if not psutil:
        return {}

    claude_proc = inbox.find_claude_ancestor()
    if claude_proc:
        try:
            session_data = inbox.claude_session_data(claude_proc, agent_override, title_override)
            inbox.record_claude_session(session_data)
            return session_data
        except Exception as e:
            sys.stderr.write(f"Warning: could not record Claude Code session: {e}\n")
            return {}

    try:
        p = psutil.Process(os.getpid())
        agy_proc = None
        terminal = None
        emulator_proc = None
        ancestry_pids = []

        curr = p
        while curr.parent():
            curr = curr.parent()
            name = curr.name().lower()
            cmd = " ".join(curr.cmdline()).lower()
            if ("agy" in name or "agy" in cmd) and not agy_proc:
                agy_proc = curr
                try:
                    terminal = curr.terminal()
                except Exception:
                    pass

            if agy_proc:
                ancestry_pids.append(curr.pid)

            if name in ("contour", "ptyxis", "gnome-terminal-server", "kitty", "alacritty", "wezterm-gui", "foot", "xterm"):
                if not emulator_proc:
                    emulator_proc = curr
            elif name == "ptyxis-agent":
                parent = curr.parent()
                if parent and "ptyxis" in parent.name().lower():
                    if not emulator_proc:
                        emulator_proc = parent
                        ancestry_pids.append(parent.pid)

        if not terminal:
            curr = p
            while curr.parent():
                curr = curr.parent()
                try:
                    t = curr.terminal()
                    if t:
                        terminal = t
                        break
                except Exception:
                    pass

        cwd = agy_proc.cwd() if (agy_proc and hasattr(agy_proc, 'cwd')) else os.getcwd()
        conv_info = get_agy_conv_info(agy_proc.pid if agy_proc else None, cwd)

        if agent_override:
            conv_info['agent'] = agent_override
        if title_override:
            conv_info['title'] = title_override

        session_data = {
            "kind": "agy",
            "agy_pid": agy_proc.pid if agy_proc else None,
            "terminal": terminal,
            "emulator_name": emulator_proc.name() if emulator_proc else None,
            "emulator_pid": emulator_proc.pid if emulator_proc else None,
            "ancestry_pids": ancestry_pids,
            "cwd": cwd,
            "conv_id": conv_info.get('conv_id'),
            "title": conv_info.get('title'),
            "agent": conv_info.get('agent'),
            "timestamp": time.time()
        }
        os.makedirs(os.path.dirname(SESSION_PATH), exist_ok=True)
        with open(SESSION_PATH, 'w') as f:
            json.dump(session_data, f, indent=2)

        return session_data
    except Exception as e:
        sys.stderr.write(f"Warning: could not record active session: {e}\n")
        return {}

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

        # Keep map size bounded to most recent 300 entries
        if len(data) > 300:
            keys = sorted(data.keys(), key=lambda k: data[k].get('timestamp', 0))
            for k in keys[:-300]:
                del data[k]

        os.makedirs(os.path.dirname(MESSAGE_MAP_PATH), exist_ok=True)
        with open(MESSAGE_MAP_PATH, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        sys.stderr.write(f"Warning: could not save message mapping: {e}\n")

def send_photo(token, chat_id, photo_path, caption="", session_data=None):
    if not os.path.exists(photo_path):
        return None
    cmd = [
        'curl', '-s', '-X', 'POST',
        # sendDocument keeps original quality, sendPhoto recompresses
        f'https://api.telegram.org/bot{token}/sendDocument',
        '-F', f'chat_id={chat_id}',
        '-F', f'document=@{photo_path}'
    ]
    if caption:
        cmd.extend(['-F', f'caption={caption[:1024]}'])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        data = json.loads(res.stdout)
        if data.get('ok'):
            msg_id = data.get('result', {}).get('message_id')
            if msg_id and session_data:
                save_message_mapping(msg_id, session_data)
            return msg_id
        return None
    except Exception as e:
        sys.stderr.write(f"Telegram sendDocument error: {e}\n")
        return None

def markdown_to_tg_html(text: str):
    images = re.findall(r'!\[([^\]]*)\]\(([^)]+)\)', text)
    text = re.sub(r'!\[([^\]]*)\]\(([^)]+)\)', r'<b>[Image: \1]</b>', text)

    blocks = []
    def save_block(m):
        blocks.append(m.group(1))
        return f"___CB_{len(blocks)-1}___"
    text = re.sub(r'```(?:\w+)?\n?(.*?)```', save_block, text, flags=re.DOTALL)

    inlines = []
    def save_inline(m):
        inlines.append(m.group(1))
        return f"___IN_{len(inlines)-1}___"
    text = re.sub(r'`([^`]+)`', save_inline, text)

    tag_placeholders = []
    def save_tag(m):
        tag_placeholders.append(m.group(0))
        return f"___TAG_{len(tag_placeholders)-1}___"
    text = re.sub(r'</?(?:b|i|code|pre|a|u|s|blockquote)(?:\s+[^>]*?)?>', save_tag, text)

    text = html.escape(text)

    for i, tag in enumerate(tag_placeholders):
        text = text.replace(f"___TAG_{i}___", tag)

    text = re.sub(r'(?m)^#{1,6}\s+(.+)$', r'<b>\1</b>', text)
    text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'(?<!\w)\*([^*]+?)\*(?!\w)', r'<i>\1</i>', text)
    text = re.sub(r'(?<!\w)_([^_]+?)_(?!\w)', r'<i>\1</i>', text)

    for i, code in enumerate(inlines):
        text = text.replace(f"___IN_{i}___", f"<code>{html.escape(code)}</code>")
    for i, code in enumerate(blocks):
        text = text.replace(f"___CB_{i}___", f"<pre><code>{html.escape(code.strip())}</code></pre>")

    return text, images

def send_text_chunk(token, chat_id, text, parse_mode="HTML", session_data=None, reply_markup=None):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {'chat_id': chat_id, 'text': text}
    if parse_mode:
        payload['parse_mode'] = parse_mode
    if reply_markup:
        payload['reply_markup'] = json.dumps(reply_markup)

    data = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp_data = json.loads(resp.read().decode())
            if resp_data.get('ok'):
                msg_id = resp_data.get('result', {}).get('message_id')
                if msg_id and session_data:
                    save_message_mapping(msg_id, session_data)
                return msg_id
            return None
    except urllib.error.HTTPError as e:
        if parse_mode == "HTML":
            fallback_payload = {'chat_id': chat_id, 'text': re.sub(r'<[^>]+>', '', text)}
            fallback_data = urllib.parse.urlencode(fallback_payload).encode()
            fallback_req = urllib.request.Request(url, data=fallback_data)
            try:
                with urllib.request.urlopen(fallback_req, timeout=15) as fresp:
                    fresp_data = json.loads(fresp.read().decode())
                    if fresp_data.get('ok'):
                        msg_id = fresp_data.get('result', {}).get('message_id')
                        if msg_id and session_data:
                            save_message_mapping(msg_id, session_data)
                        return msg_id
            except Exception as fe:
                sys.stderr.write(f"Telegram fallback send error: {fe}\n")
        sys.stderr.write(f"Telegram send error: {e}\n")
        return None
    except Exception as e:
        sys.stderr.write(f"Telegram send error: {e}\n")
        return None

def _md(text):
    return markdown_to_tg_html(text)[0]

def report_icon(title):
    t = title.lower()
    if re.search(r'fail|error|broke|blocked|down\b', t):
        return "\U0001F534"
    if re.search(r'need|waiting|decision|question|\?', t):
        return "\U0001F7E1"
    if re.search(r'done|finished|ready|pushed|live|passed|merged|green', t):
        return "✅"
    return "\U0001F535"

def split_report_items(items):
    rows = []
    for item in items:
        if '=' in item:
            label, value = item.split('=', 1)
            rows.append((label.strip(), value.strip()))
        else:
            rows.append((None, item.strip()))
    return rows

def build_report_text(title, items, footer=None):
    """Title line, then a bold label with its value underneath, one blank line between rows."""
    out = [f"{report_icon(title)} <b>{_md(title)}</b>"]
    for label, value in split_report_items(items):
        out.append("")
        if label:
            out.append(f"<b>{_md(label)}</b>")
        out.append(_md(value))
    if footer:
        out.append("")
        out.append(f"<i>{html.escape(footer)}</i>")
    return "\n".join(out)

CARD_CSS = (
    ":root{color-scheme:light dark}"
    "body{margin:0;padding:14px 16px;font:15px/1.4 system-ui,-apple-system,Roboto,sans-serif}"
    "h1{font-size:17px;margin:0 0 8px}"
    ".r{display:flex;gap:12px;padding:8px 0;border-top:1px solid rgba(128,128,128,.28)}"
    ".l{flex:0 0 32%;opacity:.62;font-size:13px;padding-top:1px}"
    ".v{flex:1;min-width:0;overflow-wrap:anywhere}"
    ".f{opacity:.5;font-size:12px;padding-top:8px;border-top:1px solid rgba(128,128,128,.28)}"
)

def build_report_card(title, items, footer=None):
    """Static HTML card for sendWidget (Bot API 10.4). No scripts, no outside requests."""
    rows = split_report_items(items)
    parts = [f"<style>{CARD_CSS}</style><h1>{report_icon(title)} {html.escape(title)}</h1>"]
    for label, value in rows:
        if label:
            parts.append(f'<div class="r"><div class="l">{html.escape(label)}</div><div class="v">{html.escape(value)}</div></div>')
        else:
            parts.append(f'<div class="r"><div class="v">{html.escape(value)}</div></div>')
    if footer:
        parts.append(f'<div class="f">{html.escape(footer)}</div>')
    chars = sum(len(v) for _, v in rows)
    height = 64 + 42 * len(rows) + 20 * (chars // 28) + (30 if footer else 0)
    return "".join(parts), max(80, min(600, height))

REPORTS_PATH = os.path.join(BASE_DIR, 'reports.jsonl')
STATUS_URL_PATH = os.path.join(BASE_DIR, 'status_url')

def log_report(title, items):
    """Keep the last 50 reports for the status page. Never fails a send."""
    try:
        lines = []
        if os.path.exists(REPORTS_PATH):
            with open(REPORTS_PATH, encoding='utf-8') as f:
                lines = f.readlines()[-49:]
        rows = [[label, value] for label, value in split_report_items(items)]
        lines.append(json.dumps({'ts': int(time.time()), 'title': title, 'rows': rows}) + "\n")
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(REPORTS_PATH, 'w', encoding='utf-8') as f:
            f.writelines(lines)
    except Exception as e:
        sys.stderr.write(f"Warning: could not log report: {type(e).__name__}\n")

def status_button():
    """An 'Open status' button while the status page (statusapp.py) is running, else None."""
    try:
        with open(STATUS_URL_PATH) as f:
            url = f.read().strip()
    except OSError:
        return None
    if not url.startswith('https://'):
        return None
    return {'inline_keyboard': [[{'text': 'Open status', 'web_app': {'url': url}}]]}

def send_widget(token, chat_id, widget_html, height, caption, session_data=None):
    """Returns the message id, or None when the widget is refused (caller falls back to text)."""
    url = f"https://api.telegram.org/bot{token}/sendWidget"
    payload = {'chat_id': chat_id, 'html': widget_html, 'height': height,
               'caption': caption[:1024], 'parse_mode': 'HTML'}
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode()).get('description', '')
        except Exception:
            desc = ''
        sys.stderr.write(f"Telegram sendWidget refused ({e.code}): {desc}\n")
        return None
    except Exception as e:
        sys.stderr.write(f"Telegram sendWidget error: {type(e).__name__}\n")
        return None
    if data.get('ok'):
        msg_id = data.get('result', {}).get('message_id')
        if msg_id and session_data:
            save_message_mapping(msg_id, session_data)
        return msg_id
    return None

def main():
    parser = argparse.ArgumentParser(description="Outbound sender for tg-bridge")
    parser.add_argument('--agent', default=None, help="Agent name override")
    parser.add_argument('--title', default=None, help="Conversation title override")
    parser.add_argument('--no-header', action='store_true', help="Do not include agent/conversation header")
    parser.add_argument('--no-record', action='store_true',
                        help="Do not write active session or message map (used for listener acks)")
    parser.add_argument('--report', action='store_true',
                        help="First argument is the title, the rest are Label=value rows or plain lines")
    parser.add_argument('--card', action='store_true',
                        help="With --report: send as an HTML widget card, falling back to text")
    parser.add_argument('content', nargs='*', help="Message text or image file path")

    args = parser.parse_args()

    if args.no_record:
        session_data = {}
    else:
        session_data = record_active_session(agent_override=args.agent, title_override=args.title)

    agent_name = session_data.get('agent', 'Antigravity')
    conv_title = session_data.get('title', 'Session')

    token, chat_id = load_credentials()

    if args.report:
        if not args.content:
            sys.stderr.write("Usage: tg-bridge report [--card] <title> [Label=value | line]...\n")
            sys.exit(1)
        title, items = args.content[0], args.content[1:]
        footer = None if args.no_header else f"{agent_name} \u00b7 {conv_title}"
        log_report(title, items)
        if args.card:
            card, height = build_report_card(title, items, footer)
            caption = f"{report_icon(title)} <b>{html.escape(title)}</b>"
            if send_widget(token, chat_id, card, height, caption, session_data=session_data):
                return
        send_text_chunk(token, chat_id, build_report_text(title, items, footer),
                        parse_mode="HTML", session_data=session_data, reply_markup=status_button())
        return

    if args.content:
        first_arg = args.content[0]
        # any file goes as document (original quality); images, xlsx, pdf...
        if os.path.isfile(first_arg):
            caption_text = " ".join(args.content[1:]) if len(args.content) > 1 else ""
            if not args.no_header:
                prefix = f"[{agent_name} | {conv_title}] "
                caption_text = prefix + caption_text if caption_text else prefix.strip()
            send_photo(token, chat_id, first_arg, caption=caption_text, session_data=session_data)
            return
        raw_text = " ".join(args.content)
    else:
        raw_text = sys.stdin.read()

    if not raw_text.strip():
        return

    formatted, images = markdown_to_tg_html(raw_text)

    # plain messages show on the status page too: first line as the title, the next few lines under it
    if not args.no_record:
        plain = [re.sub(r'[*`_]', '', l).strip() for l in raw_text.splitlines() if l.strip()]
        if plain:
            log_report(plain[0][:120], [l[:200] for l in plain[1:7]])

    # Attach conversation header
    if not args.no_header:
        header = f"<b>[Agent: {html.escape(agent_name)} | {html.escape(conv_title)}]</b>\n\n"
        formatted = header + formatted

    # Send embedded images first
    for alt, img_path in images:
        clean_path = img_path.replace('file://', '')
        if os.path.exists(clean_path):
            img_caption = f"[{agent_name} | {conv_title}] {alt or 'Image attachment'}"
            send_photo(token, chat_id, clean_path, caption=img_caption, session_data=session_data)

    max_len = 3800
    if len(formatted) <= max_len:
        send_text_chunk(token, chat_id, formatted, parse_mode="HTML", session_data=session_data)
    else:
        lines = formatted.split("\n")
        current_chunk = []
        current_len = 0
        for line in lines:
            if current_len + len(line) + 1 > max_len:
                send_text_chunk(token, chat_id, "\n".join(current_chunk), parse_mode="HTML", session_data=session_data)
                current_chunk = [line]
                current_len = len(line)
            else:
                current_chunk.append(line)
                current_len += len(line) + 1
        if current_chunk:
            send_text_chunk(token, chat_id, "\n".join(current_chunk), parse_mode="HTML", session_data=session_data)

if __name__ == '__main__':
    main()
