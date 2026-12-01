#!/usr/bin/env bash
# install.sh: Setup and deployment script for tg-bridge
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SHARE_DIR="${HOME}/.local/share/tg-bridge"
SYSTEMD_DIR="${HOME}/.config/systemd/user"

echo "==> Installing tg-bridge..."

# 1. Ensure target directories exist
mkdir -p "$BIN_DIR" "$SHARE_DIR" "$SHARE_DIR/images" "$SHARE_DIR/inbox" "$SYSTEMD_DIR"
mkdir -p -m 700 "$SHARE_DIR/files"

# 2. Deploy binary controller
echo "==> Linking CLI binary to $BIN_DIR/tg-bridge"
ln -sf "$SCRIPT_DIR/bin/tg-bridge" "$BIN_DIR/tg-bridge"
chmod +x "$BIN_DIR/tg-bridge"

# 3. Deploy daemon scripts (symlinked for live development)
echo "==> Linking daemon scripts to $SHARE_DIR"
ln -sf "$SCRIPT_DIR/src/listener.py" "$SHARE_DIR/listener.py"
ln -sf "$SCRIPT_DIR/src/sender.py" "$SHARE_DIR/sender.py"
ln -sf "$SCRIPT_DIR/src/inbox.py" "$SHARE_DIR/inbox.py"
ln -sf "$SCRIPT_DIR/src/hotline.py" "$SHARE_DIR/hotline.py"
ln -sf "$SCRIPT_DIR/src/tgapi.py" "$SHARE_DIR/tgapi.py"
ln -sf "$SCRIPT_DIR/src/halt-hook.sh" "$SHARE_DIR/halt-hook.sh"
ln -sf "$SCRIPT_DIR/src/statusapp.py" "$SHARE_DIR/statusapp.py"
ln -sf "$SCRIPT_DIR/src/statusapp.html" "$SHARE_DIR/statusapp.html"
chmod +x "$SHARE_DIR/listener.py" "$SHARE_DIR/sender.py" "$SHARE_DIR/inbox.py"

# 4. Deploy systemd unit
echo "==> Installing systemd user unit to $SYSTEMD_DIR/tg-bridge.service"
cp "$SCRIPT_DIR/systemd/tg-bridge.service" "$SYSTEMD_DIR/tg-bridge.service"
cp "$SCRIPT_DIR/systemd/tg-bridge-status.service" "$SYSTEMD_DIR/tg-bridge-status.service"

# 5. Reload systemd daemon
systemctl --user daemon-reload

echo "==> Checking dependencies..."
python3 -c "import psutil" 2>/dev/null || {
    echo "Warning: python3 psutil is required to find sessions. Without it every message is saved as pending."
    echo "         Install via: pip install -r requirements.txt or sudo dnf install python3-psutil"
}

CRED="${HOME}/Documents/tg.txt"
if [ -f "$CRED" ] && [ -n "$(find "$CRED" -perm /077 2>/dev/null)" ]; then
    echo "Warning: $CRED can be read by other users. Run: chmod 600 $CRED"
fi

if ! grep -qs "halt-hook" "${HOME}/.claude/settings.json" "${HOME}/.claude/settings.local.json"; then
    echo "Note: the /stop halt hook is not in ~/.claude/settings.json, so /stop cannot halt Claude."
    echo "      The README shows the lines to add."
fi

if [ "$(loginctl show-user "$USER" --property=Linger --value 2>/dev/null)" != "yes" ]; then
    echo "Note: the listener starts only after you log in. To start it at boot: loginctl enable-linger $USER"
fi

which wl-copy >/dev/null 2>&1 || echo "Warning: wl-copy (wl-clipboard) not found in PATH."
which ydotool >/dev/null 2>&1 || echo "Warning: ydotool not found in PATH."

echo ""
echo "Installation complete!"
echo "Commands:"
echo "  tg-bridge start    # Start the background bridge daemon"
echo "  tg-bridge status   # Check daemon status"
echo "  tg-bridge logs     # View live journal logs"
echo "  tg-bridge send     # Send message or image to Telegram"
echo "  tg-bridge inbox    # Read Telegram replies queued for this Claude Code session"
