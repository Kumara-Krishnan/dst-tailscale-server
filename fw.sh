#!/bin/sh
# Host-network firewall keeper for the DST network (runs in the dst-fw container).
# Stops anything on the DST Docker network from opening new connections to:
#   - the Docker host itself (INPUT), and
#   - private/LAN ranges, including the home LAN's public IPv6 prefix (FORWARD via DOCKER-USER).
# Replies to connections the outside world opened (players, Steam, Klei) still flow.
set -u

V4NET="${DST_V4NET:?}"
V6NET="${DST_V6NET:?}"
LAN_IF="${LAN_IF:?}"
PRIV4="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 224.0.0.0/4"
PRIV6="fc00::/7 fe80::/10 ff00::/8"

log() { echo "[dst-fw $(date '+%F %T')] $*"; }

lan_prefixes6() {
  # Global /64s on the LAN interface (dynamic, from the ISP's router advertisements).
  ip -6 -o addr show dev "$LAN_IF" scope global 2>/dev/null \
    | awk '{print $4}' | cut -d/ -f1 \
    | awk -F: '{printf "%s:%s:%s:%s::/64\n", $1,$2,$3,$4}' | sort -u
}

ensure_jump() { # $1=cmd $2=parent chain $3=src $4=target
  $1 -C "$2" -s "$3" -j "$4" 2>/dev/null || $1 -I "$2" 1 -s "$3" -j "$4"
}

build() {
  P6="$1"
  for c in iptables ip6tables; do
    $c -N DST-FWD 2>/dev/null; $c -F DST-FWD
    $c -N DST-IN 2>/dev/null;  $c -F DST-IN
    $c -N DOCKER-USER 2>/dev/null
    $c -A DST-FWD -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
    $c -A DST-IN  -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
    # Tailscale's own WireGuard packets (tailscaled owns UDP 41641; the game can't bind it)
    # may reach LAN devices, so your own PCs get a direct path instead of a relay.
    # Tailscale's access rules still decide what those encrypted packets can carry.
    $c -A DST-FWD -p udp --sport "${TS_PORT:-41641}" -j RETURN
  done
  for n in $PRIV4; do iptables -A DST-FWD -d "$n" -j REJECT; done
  for n in $PRIV6 $P6; do ip6tables -A DST-FWD -d "$n" -j REJECT; done
  # To the host: only neighbour discovery / ICMPv6 control traffic (needed for IPv6 to work).
  ip6tables -A DST-IN -p ipv6-icmp -j RETURN
  iptables  -A DST-IN -j REJECT
  ip6tables -A DST-IN -j REJECT
  ensure_jump iptables  DOCKER-USER "$V4NET" DST-FWD
  ensure_jump ip6tables DOCKER-USER "$V6NET" DST-FWD
  ensure_jump iptables  INPUT "$V4NET" DST-IN
  ensure_jump ip6tables INPUT "$V6NET" DST-IN
}

cleanup() {
  log "stopping; leaving rules in place (fail closed)"
  exit 0
}
trap cleanup TERM INT

last=""
while :; do
  cur="$(lan_prefixes6 | tr '\n' ' ')"
  # Rebuild when the LAN prefix changes, or if our jumps went missing (e.g. Docker/ufw reload).
  if [ "$cur" != "$last" ] \
     || ! iptables -C INPUT -s "$V4NET" -j DST-IN 2>/dev/null \
     || ! iptables -C DOCKER-USER -s "$V4NET" -j DST-FWD 2>/dev/null \
     || ! ip6tables -C DOCKER-USER -s "$V6NET" -j DST-FWD 2>/dev/null; then
    build "$cur"
    log "rules applied; LAN IPv6 prefixes blocked: ${cur:-none}"
    last="$cur"
  fi
  sleep 30 & wait $!
done
