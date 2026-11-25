#!/bin/bash
# One-shot setup for the Don't Starve Together server. Run on the Linux host, from this folder.
# Safe to re-run: existing settings, token, world and Tailscale login are kept.
#
#   ./setup.sh                          new world (asks for name, password, Klei token)
#   ./setup.sh --restore dst-XXXX.tar.gz   bring back a world from ./dst backup / backup.sh
#
# Non-interactive: set DST_NAME, DST_PASSWORD, DST_TOKEN_FILE (and optionally DST_DESCRIPTION,
# DST_MAX_PLAYERS) in the environment.
set -euo pipefail
cd "$(dirname "$0")"

CLUSTER_PARENT=data/saves/DoNotStarveTogether
CLUSTER_DIR=$CLUSTER_PARENT/Cluster_1
RESTORE=""

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }
ask()  { local p="$1" d="${2:-}" a; read -rp "$p${d:+ [$d]}: " a; echo "${a:-$d}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --restore) RESTORE="${2:?--restore needs a backup file}"; shift 2 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

# ---------------------------------------------------------------------------------------------
say "Checking the host"
command -v docker >/dev/null || die "Docker is not installed (https://docs.docker.com/engine/install/)."
docker compose version >/dev/null 2>&1 || die "The Docker Compose plugin is missing."
docker info >/dev/null 2>&1 || die "Can't talk to Docker. Add yourself to the docker group, then log in again."
[ -c /dev/net/tun ] || die "/dev/net/tun is missing; Tailscale needs it."
echo "Docker $(docker version --format '{{.Server.Version}}'), $(docker compose version --short)"

# ---------------------------------------------------------------------------------------------
say "Settings (.env)"
if [ ! -f .env ]; then
  cp .env.example .env
  lan_if=$(ip route get 1.1.1.1 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -1)
  lan_if=$(ask "Network interface facing your home LAN" "${lan_if:-eth0}")
  sed -i "s/^LAN_IF=.*/LAN_IF=$lan_if/" .env
  echo "Wrote .env (LAN_IF=$lan_if)."
else
  echo ".env exists; keeping it."
fi
set -a; . ./.env; set +a
[ -n "${LAN_IF:-}" ] || die "LAN_IF is empty in .env"
ip link show "$LAN_IF" >/dev/null 2>&1 || die "Interface $LAN_IF (LAN_IF in .env) doesn't exist."

mkdir -p data/{game,saves,ugc,steamcmd,steam,tailscale} "$CLUSTER_PARENT" backups
chmod 700 backups

# ---------------------------------------------------------------------------------------------
say "World and server settings"
if [ -n "$RESTORE" ]; then
  [ -f "$RESTORE" ] || die "No such backup: $RESTORE"
  [ -e "$CLUSTER_DIR/cluster.ini" ] && die "$CLUSTER_DIR already has a world; move it away before restoring."
  tar -xzf "$RESTORE" -C "$CLUSTER_PARENT"
  [ -f "$CLUSTER_DIR/cluster.ini" ] || die "That backup doesn't contain Cluster_1/cluster.ini."
  echo "Restored world from $RESTORE."
fi

if [ ! -f "$CLUSTER_DIR/cluster.ini" ]; then
  name="${DST_NAME:-$(ask "Server name" "My DST Server")}"
  desc="${DST_DESCRIPTION:-$(ask "Description" "Private server. Friends only.")}"
  maxp="${DST_MAX_PLAYERS:-$(ask "Max players" "8")}"
  pass="${DST_PASSWORD:-}"
  while [ -z "$pass" ]; do read -rsp "Server password (friends type this to join): " pass; echo; done
  key=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)
  mkdir -p "$CLUSTER_DIR"
  for s in Master Caves; do [ -d "$CLUSTER_DIR/$s" ] || cp -r "templates/$s" "$CLUSTER_DIR/"; done
  esc() { printf '%s' "$1" | sed -e 's/[\/&|]/\\&/g'; }
  sed -e "s|__NAME__|$(esc "$name")|" -e "s|__DESCRIPTION__|$(esc "$desc")|" \
      -e "s|__PASSWORD__|$(esc "$pass")|" -e "s|__MAX_PLAYERS__|$(esc "$maxp")|" \
      -e "s|__CLUSTER_KEY__|$key|" templates/cluster.ini.template > "$CLUSTER_DIR/cluster.ini"
  chmod 600 "$CLUSTER_DIR/cluster.ini"
  echo "Created a new world: $name (Relaxed, caves, pauses when empty)."
else
  echo "Keeping existing settings in $CLUSTER_DIR/cluster.ini."
fi

if [ ! -s "$CLUSTER_DIR/cluster_token.txt" ]; then
  if [ -n "${DST_TOKEN_FILE:-}" ]; then
    tr -d '\r\n' < "$DST_TOKEN_FILE" > "$CLUSTER_DIR/cluster_token.txt"
  else
    echo "Get a server token: accounts.klei.com → Games → Don't Starve Together → Game Servers → Add New Server."
    token=""
    while [ -z "$token" ]; do read -rsp "Paste the Klei cluster token (hidden): " token; echo; done
    printf '%s' "$token" > "$CLUSTER_DIR/cluster_token.txt"; unset token
  fi
  chmod 600 "$CLUSTER_DIR/cluster_token.txt"
  echo "Saved the Klei token."
else
  echo "Klei token already present."
fi

# ---------------------------------------------------------------------------------------------
say "Building images"
docker compose build

# tailscaled runs as root with no capabilities, so its state folder must be root-owned.
if [ "$(stat -c %u data/tailscale)" != 0 ]; then
  docker run --rm --entrypoint sh -v "$PWD/data/tailscale:/d" local/dst-fw:1 \
    -c 'chown 0:0 /d && chmod 700 /d'
fi

# ---------------------------------------------------------------------------------------------
say "Starting the firewall and the Tailscale node"
docker compose up -d dst-fw ts

ts_state() { docker exec dst-ts tailscale status --json 2>/dev/null | sed -n 's/.*"BackendState": *"\([^"]*\)".*/\1/p' | head -1; }
ts_url()   { docker exec dst-ts tailscale status --json 2>/dev/null | sed -n 's/.*"AuthURL": *"\([^"]*\)".*/\1/p' | head -1; }

shown=""
for _ in $(seq 1 450); do   # up to 15 minutes
  st=$(ts_state || true)
  [ "$st" = Running ] && break
  url=$(ts_url || true)
  if [ -n "$url" ] && [ "$url" != "$shown" ]; then
    cat <<EOF

  Sign the game node in to your tailnet:  $url

  Before clicking Connect, make sure your tailnet policy has tag "${TS_TAG:-tag:dst}"
  (see tailscale-policy.example.hujson). Waiting here until it's connected...
EOF
    shown="$url"
  fi
  sleep 2
done
[ "$(ts_state)" = Running ] || die "The Tailscale node didn't connect. Check: docker logs dst-ts"
ts_ip=$(docker exec dst-ts tailscale ip -4 | head -1)
echo "Tailscale node ${TS_HOSTNAME:-dst} is up at $ts_ip."

# ---------------------------------------------------------------------------------------------
say "Starting the game (first start downloads ~4.5 GB)"
docker compose up -d dst
echo "Waiting for both worlds to come up (a new world takes a few minutes)..."
for _ in $(seq 1 360); do   # up to 30 minutes
  logs=$(docker logs dst 2>&1 | tail -n 400)
  echo "$logs" | grep -q "is now connected" && break
  echo "$logs" | grep -q "exited (status" && { docker logs dst 2>&1 | tail -n 30; die "A shard crashed; see above."; }
  sleep 5
done
docker logs dst 2>&1 | grep -q "is now connected" || die "The game didn't finish starting. Check: docker logs dst"

# The watchdog restarts anything Docker gave up on (e.g. wrong start order after a power cut).
if ! crontab -l 2>/dev/null | grep -qF "$PWD/watchdog.sh"; then
  (crontab -l 2>/dev/null; echo "* * * * * $PWD/watchdog.sh") | crontab -
  echo "Added the every-minute watchdog to your crontab."
fi

cat <<EOF

Done. The server is running and comes back by itself after reboots, power cuts and crashes
(make sure the BIOS powers the machine back on after a power failure).

Next:
  1. Tailscale admin console → Machines → ${TS_HOSTNAME:-dst} → ⋯ → Share… (one link per friend).
  2. Friends install Tailscale, accept the link, then in Don't Starve Together press ~ and type:
       c_connect("$ts_ip", 10999, "<server password>")
  3. Manage it from your computer with the ./dst script (see README).

Optional nightly backup (04:30) and update restart (05:00): add to your crontab (crontab -e):
  30 4 * * * $PWD/backup.sh >> $PWD/backups/cron.log 2>&1
  0 5 * * * cd $PWD && docker compose restart dst >> $PWD/backups/cron.log 2>&1
EOF
