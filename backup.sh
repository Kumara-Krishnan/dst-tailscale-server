#!/bin/bash
# Back up the DST cluster (worlds, settings, token) on the server. Keeps the newest $KEEP.
# Run from cron or by hand: ./backup.sh (from this folder)
set -euo pipefail
cd "$(dirname "$0")"
KEEP="${KEEP:-14}"
SRC=data/saves/DoNotStarveTogether/Cluster_1
DEST=backups
mkdir -p "$DEST"; chmod 700 "$DEST"

# Ask the running server to save first, so the backup has the latest state.
if docker ps --format '{{.Names}}' | grep -qx dst; then
  for s in Master Caves; do
    timeout 5 docker exec dst bash -c "echo 'c_save()' > /tmp/$s.console" 2>/dev/null || true
  done
  sleep 10
fi

f="$DEST/dst-$(date +%Y%m%d-%H%M).tar.gz"
tar -czf "$f" --exclude='*/server_log.txt' --exclude='*/server_chat_log.txt' \
  -C "$(dirname "$SRC")" "$(basename "$SRC")"
chmod 600 "$f"
ls -1t "$DEST"/dst-*.tar.gz | tail -n +$((KEEP + 1)) | xargs -r rm -f
echo "backup: $f ($(du -h "$f" | cut -f1)); keeping newest $KEEP"
