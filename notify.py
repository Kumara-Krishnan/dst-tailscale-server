#!/usr/bin/env python3
"""Post a Telegram message when someone joins or leaves the DST server.

Follows `docker logs -f dst`, reads the Master shard's "[Join/Leave Announcement] <name>" lines and
posts one short message per event, e.g.

    🟢 Alice joined - 2 online: Bob, Alice
    🔴 Bob left - 1 online: Alice

Only the player's display name is posted: never IPs, Steam IDs or the server password.

Until notify.env holds a bot token and chat id it only prints what it would send (dry run), so it is
safe to leave running. notify.env is re-read for every message; no restart needed after editing it.

    notify.py                                                  follow the live server (the service)
    docker logs dst 2>&1 | notify.py --stdin --dry-run --no-delay    replay old logs to test
"""
import argparse
import datetime
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(HERE, "notify.env")
CONTAINER = "dst"
LEAVE_DELAY = 45  # seconds a "left" message is held back; a quick rejoin inside it sends nothing

# Join/leave announcements are cluster-wide and logged by both shards: read Master only.
EVENT = re.compile(r"^\[Master\] \[[\d:]+\]: \[(Join|Leave) Announcement\] (.+?)\s*$")
RESTART = re.compile(r"^\[Master\] \[[\d:]+\]: Starting Up\s*$")


def log(msg):
    print(f"{datetime.datetime.now():%F %T} {msg}", flush=True)


def read_env():
    cfg = {}
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    cfg[key.strip()] = value.strip().strip("\"'")
    except FileNotFoundError:
        pass
    return cfg


class Notifier:
    def __init__(self, dry_run=False, leave_delay=LEAVE_DELAY):
        self.dry_run = dry_run
        self.leave_delay = leave_delay
        self.lock = threading.Lock()
        self.online = []   # display names, in join order
        self.pending = {}  # name -> Timer for a "left" message still being held back

    # -- reading the log ----------------------------------------------------------------------
    def handle(self, line, quiet=False):
        """quiet=True updates who is online without sending anything (used to catch up)."""
        if RESTART.match(line):
            self.restart(quiet)
            return
        m = EVENT.match(line)
        if m:
            (self.join if m.group(1) == "Join" else self.leave)(m.group(2), quiet)

    def roster(self):  # call with the lock held
        if not self.online:
            return "nobody online now"
        return f"{len(self.online)} online: {', '.join(self.online)}"

    def join(self, name, quiet=False):
        with self.lock:
            timer = self.pending.pop(name, None)
            if timer:  # quick reconnect: they never really left
                timer.cancel()
                return
            if name in self.online:
                return
            self.online.append(name)
            text = f"🟢 {name} joined - {self.roster()}"
        if not quiet:
            self.send(text)

    def leave(self, name, quiet=False):
        with self.lock:
            if name not in self.online or name in self.pending:
                return
            if not quiet and self.leave_delay > 0:
                timer = threading.Timer(self.leave_delay, self.finish_leave, args=(name, False, True))
                timer.daemon = True
                self.pending[name] = timer
                timer.start()
                return
        self.finish_leave(name, quiet)

    def finish_leave(self, name, quiet=False, from_timer=False):
        with self.lock:
            if from_timer and self.pending.pop(name, None) is None:
                return  # they rejoined while this timer was firing
            if name not in self.online:
                return
            self.online.remove(name)
            text = f"🔴 {name} left - {self.roster()}"
        if not quiet:
            self.send(text)

    def restart(self, quiet=False):
        """The server (re)started, so anyone still listed as online was disconnected."""
        with self.lock:
            stale = list(self.online)
            for timer in self.pending.values():
                timer.cancel()
            self.pending.clear()
        for name in stale:
            self.finish_leave(name, quiet)

    # -- posting ------------------------------------------------------------------------------
    def send(self, text):
        cfg = read_env()
        token, chat = cfg.get("TG_BOT_TOKEN", ""), cfg.get("TG_CHAT_ID", "")
        if self.dry_run or not token or not chat:
            log(f"[dry-run] {text}")
            return
        fields = {"chat_id": chat, "text": text}
        if cfg.get("TG_SILENT", "").lower() in ("1", "true", "yes"):
            fields["disable_notification"] = "true"
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        body = urllib.parse.urlencode(fields).encode()
        for attempt in (1, 2, 3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=15) as r:
                    r.read()
                log(f"sent: {text}")
                return
            except urllib.error.HTTPError as e:
                log(f"Telegram refused the message (HTTP {e.code}): {e.read()[:200].decode('utf8', 'replace')}")
                if e.code != 429 and e.code < 500:
                    return
            except Exception as e:  # never log the URL: it contains the bot token
                log(f"send failed ({type(e).__name__}), attempt {attempt}")
            time.sleep(3 * attempt)


# -- running ----------------------------------------------------------------------------------
def container_started_at():
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", CONTAINER],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def follow_live(n):
    since = utc_now()
    started = container_started_at()
    if started:  # catch up on who is already online, silently
        past = subprocess.run(["docker", "logs", "--since", started, CONTAINER],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        for line in past.stdout.splitlines():
            n.handle(line, quiet=True)
        log(f"started; {len(n.online)} online: {', '.join(n.online) or '-'}")
    while True:
        p = subprocess.Popen(["docker", "logs", "-f", "--since", since, CONTAINER],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             errors="replace", bufsize=1)
        for line in p.stdout:
            n.handle(line.rstrip("\n"))
        p.wait()  # the stream ends when the container stops; pick it up again after it restarts
        since = utc_now()
        time.sleep(5)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stdin", action="store_true", help="read log lines from stdin instead of Docker")
    ap.add_argument("--dry-run", action="store_true", help="print messages, never send them")
    ap.add_argument("--no-delay", action="store_true", help="send 'left' messages immediately")
    args = ap.parse_args()
    n = Notifier(dry_run=args.dry_run, leave_delay=0 if args.no_delay else LEAVE_DELAY)
    if args.stdin:
        for line in sys.stdin:
            n.handle(line.rstrip("\n"))
    else:
        follow_live(n)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
