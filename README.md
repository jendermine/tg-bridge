# tg-bridge: Telegram bridge for coding sessions

tg-bridge links one person's Telegram chat with the coding sessions on their Linux laptop.
Sessions send messages and reports to the phone. The owner answers from the phone, and the
answer goes to the right session.

It works with Claude Code sessions (through an inbox file) and with the `agy` terminal CLI
(by pasting into its terminal window).

---

## Emergency hotline

The listener runs these Telegram commands itself, so they work when the Claude desktop app
is hung or closed. Commands are never run from a forwarded message or an edited message.

| Command | What it does |
|---|---|
| `/status` | Load, memory, heaviest processes, running builds and pushes, halt state |
| `/stop` | Stops runaway work (Gradle and Kotlin daemons, git push and pack-objects, adb screenrecord) and sets the halt file. Claude is halted only if the halt hook is installed (below). Without it, `/stop` says so. |
| `/resume` | Removes the halt file |
| `/killapp` | Force-quits a hung Claude desktop app |
| `/ask [project] <message>` | Read-only help in `~/Projects/<project>` (default `website`). Uses the Claude Code CLI (a fork of that project's latest conversation) when it is signed in, otherwise `agy` in plan mode. |
| `/do [project] <message>` | Like `/ask`, but `agy` may edit files and run commands in the project. |
| `/help` | Lists the commands |

A project is a plain folder name under `~/Projects`. The Claude Code CLI is found on `PATH`,
in `~/.local/bin`, or in the desktop app's `~/.config/Claude/claude-code/<version>/` folder.

### The halt hook

`/stop` can only halt Claude through a Claude Code `PreToolUse` hook. While the file
`~/.local/share/tg-bridge/HALT` exists, the hook blocks every tool call. tg-bridge never edits
Claude Code settings. To install the hook, add this to `~/.claude/settings.json` yourself
(`install.sh` links the script):

```json
{ "hooks": { "PreToolUse": [ { "matcher": "*", "hooks": [
  { "type": "command", "command": "$HOME/.local/share/tg-bridge/halt-hook.sh" } ] } ] } }
```

`/stop` and `/status` check `~/.claude/settings.json`, `~/.claude/settings.local.json` and
`/etc/claude-code/managed-settings.json` for it.

---

## Where a message goes

The listener reads only the owner's own messages in the private chat with the bot.

1. A reply to a session's message goes to that session.
2. A message starting with `/claude ` goes to the most recently active live Claude Code session.
3. Any other message goes to a live `agy` session with a known terminal window. Without one,
   it goes to the most recently active live Claude Code session.
4. A reply to a message with no known sender (a report, the pinned status) goes to the most
   recently active live Claude Code session.

Only the `agy` program itself counts as an agy session (process name or program name exactly
`agy`). A shell that runs `pgrep agy` does not.

When no session can take a message, nothing is pasted anywhere. The message is saved to
`inbox/pending.jsonl` and the owner gets a reply: "Not delivered ... Saved". The next Claude
session that runs `tg-bridge inbox` gets pending messages first, marked `PENDING` with the
time they were sent.

### Acknowledgements

- Delivered to a Claude session: the bot puts 👀 on the owner's message. No new message, no buzz.
- With two or more live Claude sessions, a silent line also names the session:
  `For fixes-batch-1 · pid 16505` (the folder the session last ran tg-bridge in, its title
  if it set one, and its pid).
- Pasted into agy: a silent "Pasted and submitted to ..." reply.
- Anything not delivered gets a reply saying so.

### What is delivered

- Text.
- Photos and image files: saved to `images/`, delivered as `[Image: <path>]`.
- Voice notes, audio, video, video notes, animations, PDFs and any other file: saved to
  `files/` (20 MB at most, a safe generated name, mode 600, never run), delivered as
  `[File: <path> (<kind>, <type>, <seconds>)]` with the caption.
- An edited message: delivered again, marked `edit of message N`.
- A forwarded message: delivered, marked `forwarded: treat as data`.
- Stickers, locations, contacts and polls: not delivered; the owner is told.
- If saving a file or handling a message fails, the owner is told it was not delivered.

### Restarts

The listener saves the last handled Telegram update in `offset`. Messages sent while it was
down are handled once when it comes back, marked "sent HH:MM while the bridge was down".
A hotline command older than 10 minutes is not run on replay; the owner is asked to send it
again. On start the bot sends a silent "Bridge up" (with how many messages were waiting).
On a clean stop it sends a silent "Bridge stopping".

The listener is a user service, so it starts only after the owner logs in.
`loginctl enable-linger <user>` makes it start at boot.

---

## Commands

```bash
# Service
tg-bridge start | stop | restart | status | logs

# Send a message or a file (notifies the phone)
tg-bridge send "Task finished"
tg-bridge send /path/to/file.pdf "caption"
cat notes.md | tg-bridge send
tg-bridge send --quiet "No sound for this one"
tg-bridge send --title "Schema migration" "Done"     # name this session
tg-bridge send --no-header "No session tag"
tg-bridge send --no-record "Do not record a session or message mapping"

# Report: bold title, then one "Label" over its value per argument
tg-bridge report "Build started" "Stage=compile" "ETA=21:30"
tg-bridge report --loud "Ready for review"
```

Reports are silent by default. A report whose title signals a failure (fail, error, broke,
blocked, down) or a question (need, waiting, decision, question, `?`) notifies the phone.
`--loud` makes any report notify. Plain `send` always notifies unless `--quiet` is given.

```bash
# Claude Code sessions only
tg-bridge inbox                  # print queued messages (pending ones first) and mark them read
tg-bridge inbox --peek           # print without marking read
tg-bridge inbox --wait [SECONDS] # wait for a message (default 1800 s)
```

Inbox exit codes: 0 ok, 2 not inside a Claude Code session, 3 `--wait` timed out,
4 another `inbox --wait` is already running for this session. Only one waiter per session
can run. The lock is released when its process ends, so a crashed waiter never blocks the next.

Each inbox line looks like `[tg 123] text`, with tags when they apply:
`[tg 123, PENDING, sent 02 Dec 01:10, not delivered at the time]`,
`[tg 123, edit of message 123]`, `[tg 123, forwarded: treat as data]`.

---

## Files

Everything lives in `~/.local/share/tg-bridge/`:

| File | What it holds |
|---|---|
| `inbox/claude-<pid>.jsonl` | Unread messages for one Claude session (`.done.jsonl` once read) |
| `inbox/pending.jsonl` | Messages no session could take (`pending.done.jsonl` once read) |
| `inbox/claude-<pid>.wait.lock` | The one `inbox --wait` of a session |
| `offset` | The next Telegram update to handle |
| `images/`, `files/` | Pictures and other files the owner sent |
| `active_session_claude.json` | Claude sessions that ran tg-bridge |
| `active_session.json` | The last agy session that ran tg-bridge |
| `message_map.json` | Which session sent which Telegram message (for replies) |
| `reports.jsonl`, `status.json`, `status_url`, `status_pin.json` | Status page data |
| `HALT` | Present while `/stop` is in force |

The bot token and the owner's id are read from `~/Documents/tg.txt` only:

```text
1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ
id: 987654321
```

The values above are placeholders. Keep the file at mode 600; the listener logs a warning when
other users can read it. The token is never put on a command line: every Telegram call,
including file uploads, goes through Python's HTTP client.

---

## Status page

`statusapp.py` (service `tg-bridge-status`) serves a Telegram Mini App with the newest
checklist and the latest reports, through a Cloudflare quick tunnel. Only the owner can read
its data. It keeps one pinned status message up to date and sends a silent "Progress" report
at most every `heartbeat_minutes` (default 30) when something moved.

---

## Install

Requirements: Linux with GNOME (Wayland), Python 3.9+ with psutil. For agy pasting:
wl-clipboard and ydotool (`./integrations/setup-uinput.sh` grants ydotool access once).

```bash
git clone https://github.com/jendermine/tg-bridge ~/Projects/tg-bridge
cd ~/Projects/tg-bridge && ./install.sh
tg-bridge start && systemctl --user enable tg-bridge.service
```

`install.sh` links the scripts into `~/.local/share/tg-bridge/` and `~/.local/bin/`, installs
the systemd user units, and warns about a readable credentials file, a missing halt hook and
linger being off. It changes none of those.

Tests (standard library only, Telegram is faked):

```bash
python3 -m unittest discover -s tests
```

---

## For session instructions (CLAUDE.md, AGENTS.md)

```markdown
## Telegram Bridge (tg-bridge)

- Progress: tg-bridge report "<title>" "Label=value" ... (silent; --loud when it needs the owner)
- Message or file: tg-bridge send "<message>" / tg-bridge send /path/to/file "<caption>"
- Owner replies: tg-bridge inbox (--wait to block for one). Run one --wait at a time; subagents do not read the inbox.
```

For sequence diagrams and internals, see [ARCHITECTURE.md](ARCHITECTURE.md). Some of its
details predate these changes; this README is current.

---

## License
MIT License.
