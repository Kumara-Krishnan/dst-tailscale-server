#!/bin/bash
# Keeps the DST stack running through reboots, power cuts and crashes. Run from cron every minute:
#   * * * * * /path/to/this/folder/watchdog.sh   (setup.sh adds this for you)
# It never restarts something you stopped on purpose (./dst stop): it only acts on containers
# that Docker failed to start, and on a game that lost its network.
set -uo pipefail
cd "$(dirname "$0")"
mkdir -p backups
log() { echo "[$(date '+%F %T')] $*" >> backups/watchdog.log; }

# 1. Containers Docker tried to start and gave up on, e.g. at boot the game can start before
#    the container that owns its network ("cannot join network namespace ..."). Order matters.
for c in dst-fw dst-net dst-ts dst; do
  st=$(docker inspect -f '{{.State.Status}}|{{.State.Error}}' "$c" 2>/dev/null) || continue
  status=${st%%|*}; err=${st#*|}
  if [ "$status" != running ] && [ -n "$err" ]; then
    log "$c is $status after a failed start ($err); starting it"
    docker start "$c" >/dev/null 2>&1 || log "starting $c failed; will retry next minute"
  fi
done

# 2. Game running but cut off from its network (its namespace owner was restarted).
if [ "$(docker inspect -f '{{.State.Running}}' dst 2>/dev/null)" = true ] \
   && [ "$(docker inspect -f '{{.State.Running}}' dst-net 2>/dev/null)" = true ] \
   && ! docker exec dst test -e /sys/class/net/eth0 2>/dev/null; then
  log "dst lost its network; restarting it"
  docker restart -t 90 dst >/dev/null 2>&1 || log "restarting dst failed"
fi

# 3. Tailscale running but cut off the same way.
if [ "$(docker inspect -f '{{.State.Running}}' dst-ts 2>/dev/null)" = true ] \
   && [ "$(docker inspect -f '{{.State.Running}}' dst-net 2>/dev/null)" = true ] \
   && ! docker exec dst-ts test -e /sys/class/net/eth0 2>/dev/null; then
  log "dst-ts lost its network; restarting it"
  docker restart dst-ts >/dev/null 2>&1 || log "restarting dst-ts failed"
fi
