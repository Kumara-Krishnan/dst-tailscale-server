#!/bin/bash
# Entrypoint: update DST, install mod list, run Master + Caves shards.
# Console commands: write a line to /tmp/<Shard>.console (see dst.sh "console").
set -uo pipefail

GAME=/dst/game
SAVES=/dst/saves
CONF_DIR=DoNotStarveTogether
CLUSTER=Cluster_1
CLUSTER_DIR="$SAVES/$CONF_DIR/$CLUSTER"
BIN=dontstarve_dedicated_server_nullrenderer_x64
SHARDS=(Master Caves)

log() { echo "[run $(date '+%F %T')] $*"; }

update_game() {
  if [ ! -x /opt/steamcmd/steamcmd.sh ]; then
    cp -a /opt/steamcmd-dist/. /opt/steamcmd/
  fi
  log "updating DST (app 343050)"
  /opt/steamcmd/steamcmd.sh +force_install_dir "$GAME" +login anonymous \
    +app_update 343050 ${VALIDATE:+validate} +quit
}

if [ "${1:-}" = "update" ]; then
  update_game; exit $?
fi

if ! update_game; then
  log "update failed; continuing with the installed version"
fi
if [ ! -x "$GAME/bin64/$BIN" ]; then
  log "server binary missing after update"; sleep 60; exit 1
fi
if [ ! -s "$CLUSTER_DIR/cluster_token.txt" ]; then
  log "missing $CLUSTER_DIR/cluster_token.txt"; sleep 300; exit 1
fi

cp /dst/config/dedicated_server_mods_setup.lua "$GAME/mods/dedicated_server_mods_setup.lua"

cd "$GAME/bin64" || exit 1

# Download/update Workshop mods once, before the shards start; otherwise both shards race
# to download into the shared UGC folder and one of them skips the mod.
log "updating Workshop mods"
"./$BIN" -persistent_storage_root "$SAVES" -conf_dir "$CONF_DIR" -cluster "$CLUSTER" \
  -shard Master -ugc_directory /dst/ugc -only_update_server_mods </dev/null 2>&1 \
  | grep -E "Workshop|ModIndex|rror" | sed -u "s/^/[mods] /" || true

declare -A PIDS
for s in "${SHARDS[@]}"; do
  fifo="/tmp/$s.console"
  rm -f "$fifo"; mkfifo "$fifo"
  # <> opens the FIFO read-write so the server never sees EOF on stdin.
  ( exec "./$BIN" -console -persistent_storage_root "$SAVES" -conf_dir "$CONF_DIR" \
      -cluster "$CLUSTER" -shard "$s" -ugc_directory /dst/ugc \
      -monitor_parent_process $$ <>"$fifo" 2>&1 | sed -u "s/^/[$s] /" ) &
  PIDS[$s]=$!
  log "started $s"
done

shutdown() {
  log "shutting down: saving and stopping shards"
  for s in "${SHARDS[@]}"; do
    # Only write to live shards: opening a FIFO nobody reads blocks forever.
    kill -0 "${PIDS[$s]}" 2>/dev/null || continue
    timeout 3 bash -c "echo 'c_shutdown(true)' >'/tmp/$s.console'" 2>/dev/null || true
  done
  for _ in $(seq 1 75); do
    alive=0
    for s in "${SHARDS[@]}"; do kill -0 "${PIDS[$s]}" 2>/dev/null && alive=1; done
    [ $alive = 0 ] && break
    sleep 1
  done
  pkill -f "$BIN" 2>/dev/null || true
  exit "${1:-0}"
}
trap 'shutdown 0' TERM INT

wait -n -p EXITED
rc=$?
for s in "${SHARDS[@]}"; do [ "${PIDS[$s]}" = "${EXITED:-}" ] && who=$s; done
log "shard ${who:-?} exited (status $rc); stopping the other so Docker restarts both"
shutdown 1
