#!/bin/bash
# Install and start the optional Telegram join/leave notifier as a systemd *user* service.
# Safe to re-run. Until notify.env has a bot token and chat id it only logs what it would send.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f notify.env ]; then
  cp notify.env.example notify.env
  chmod 600 notify.env
  echo "Created notify.env: fill in TG_BOT_TOKEN and TG_CHAT_ID (the comments in it explain how)."
fi

py=/usr/bin/python3
[ -x "$py" ] || py=$(command -v python3) || { echo "python3 not found" >&2; exit 1; }

unit_dir="$HOME/.config/systemd/user"
mkdir -p "$unit_dir"
sed -e "s|__PYTHON__|$py|g" -e "s|__DIR__|$PWD|g" templates/dst-notify.service > "$unit_dir/dst-notify.service"

systemctl --user daemon-reload
systemctl --user enable --now dst-notify.service
systemctl --user restart dst-notify.service   # pick up an updated notify.py or unit

if ! loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes; then
  echo "Tip: run 'sudo loginctl enable-linger $USER' so it also starts at boot without you logging in."
fi
echo "notify: running. Logs: journalctl --user -u dst-notify -f"
