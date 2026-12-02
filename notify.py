#!/usr/bin/env python3
"""Post a Telegram message when someone joins or leaves the DST server.

Follows `docker logs -f dst`, reads the Master shard's "[Join/Leave Announcement] <name>" lines and
posts one short message per event, e.g.

    🟢 Alice joined - 2 online: Bob, Alice
    🔴 Bob left - 1 online: Alice

When the last player leaves it also posts a summary of what changed in the world since the previous
summary (see digest.py). Set DIGEST=0 in notify.env to turn that off.

Only the player's display name is posted: never IPs, Steam IDs or the server password.

Until notify.env holds a bot token and chat id it only prints what it would send (dry run), so it is
safe to leave running. notify.env is re-read for every message; no restart needed after editing it.

    notify.py                                                  follow the live server (the service)
    docker logs dst 2>&1 | notify.py --stdin --dry-run --no-delay    replay old logs to test
"""
import argparse
import datetime
import importlib.util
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
# Deaths are announced by the shard they happen in; "Spawn request" tells which character a name plays.
DEATH = re.compile(r"^\[(?:Master|Caves)\] \[([\d:]+)\]: \[(Death|Resurrect) Announcement\] (.+?)\s*$")
SPAWN = re.compile(r"^\[Master\] \[[\d:]+\]: Spawn request: (\w+) from (.+?)\s*$")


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


def load_digest():
    """digest.py, loaded by path (this script runs with -I, so sibling imports would not work).
    A broken digest must never take the join/leave notifications down with it."""
    try:
        spec = importlib.util.spec_from_file_location("dst_digest", os.path.join(HERE, "digest.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        log(f"digest disabled: {type(e).__name__}: {e}")
        return None


def log_seconds(clock):
    h, m, s = (int(p) for p in clock.split(":"))
    return h * 3600 + m * 60 + s


class Notifier:
    def __init__(self, dry_run=False, leave_delay=LEAVE_DELAY, digest=None):
        self.dry_run = dry_run
        self.leave_delay = leave_delay
        self.digest = digest
        self.lock = threading.Lock()
        self.online = []   # display names, in join order
        self.pending = {}  # name -> Timer for a "left" message still being held back
        self.session = None  # since the first player joined: start time, who played, deaths
        self.chars = {}    # character prefab -> display name, from "Spawn request" lines
        self.workers = []  # digest threads, so a replay can wait for them

    # -- reading the log ----------------------------------------------------------------------
    def handle(self, line, quiet=False):
        """quiet=True updates who is online without sending anything (used to catch up)."""
        if RESTART.match(line):
            self.restart(quiet)
            return
        m = EVENT.match(line)
        if m:
            (self.join if m.group(1) == "Join" else self.leave)(m.group(2), quiet)
            return
        m = SPAWN.match(line)
        if m:
            self.chars[m.group(1)] = m.group(2)
            if self.digest is not None and not self.dry_run:
                self.digest.remember_names({m.group(1): m.group(2)})
            return
        m = DEATH.match(line)
        if m:
            self.note(m.group(2), m.group(3), log_seconds(m.group(1)))

    def note(self, kind, text, clock):
        """Remember a death or resurrection for the session summary."""
        with self.lock:
            if self.session is None:
                return
            for _, k, t, c in self.session["deaths"]:  # both shards may log the same announcement
                if (k, t) == (kind, text) and abs(c - clock) <= 5:
                    return
            self.session["deaths"].append((time.time(), kind, text, clock))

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
            first = not self.online
            self.online.append(name)
            if first:
                self.session = {"start": time.time(), "players": [], "deaths": []}
            if self.session is not None and name not in self.session["players"]:
                self.session["players"].append(name)
            text = f"🟢 {name} joined - {self.roster()}"
        if not quiet:
            self.send(text)
            if first and self.digest_enabled():
                self.spawn(self.digest.ensure_baseline, self.dry_run)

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
            ended = self.session if not self.online else None
            if not self.online:
                self.session = None
            text = f"🔴 {name} left - {self.roster()}"
        if not quiet:
            self.send(text)
            if ended is not None and self.digest_enabled():
                self.spawn(self.post_digest, ended)

    # -- the end-of-session summary -----------------------------------------------------------
    def spawn(self, fn, *args):
        t = threading.Thread(target=fn, args=args, daemon=True)
        self.workers.append(t)
        t.start()

    def drain(self):
        for t in self.workers:
            t.join(timeout=90)

    def digest_enabled(self):
        return self.digest is not None and read_env().get("DIGEST", "1").lower() not in ("0", "false", "no", "off")

    def post_digest(self, session):
        """The last player left: save the world, compare it with how it was, post what changed."""
        cfg = read_env()
        try:
            text = self.digest.session_digest(
                players=session["players"], deaths=[d[:3] for d in session["deaths"]],
                names=dict(self.chars), started=session["start"],
                essentials=cfg.get("ESSENTIALS"), dry_run=self.dry_run)
        except Exception as e:
            log(f"digest failed: {type(e).__name__}: {e}")
            return
        if not text:
            log("digest: nothing changed, nothing posted")
            return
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
    ap.add_argument("--overview", action="store_true",
                    help="post one summary of everything since Day 1 (add --dry-run to just print it), then exit")
    ap.add_argument("--digest", action="store_true",
                    help="with --stdin: also build the end-of-session summary from the live save files")
    args = ap.parse_args()
    if args.overview:
        digest = load_digest()
        if digest is None:
            sys.exit("digest.py could not be loaded")
        text = digest.overview(essentials=read_env().get("ESSENTIALS"))
        if text:
            Notifier(dry_run=args.dry_run).send(text)
        else:
            log("no world snapshot found, nothing to post")
        return
    # A replay (--stdin) must not summarise the live world unless asked to.
    digest = None if args.stdin and not args.digest else load_digest()
    n = Notifier(dry_run=args.dry_run, leave_delay=0 if args.no_delay else LEAVE_DELAY, digest=digest)
    if args.stdin:
        for line in sys.stdin:
            n.handle(line.rstrip("\n"))
        n.drain()
    else:
        follow_live(n)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
