#!/usr/bin/env python3
"""End-of-session world digest for the DST notifier (notify.py posts it to Telegram).

When the last player leaves, notify.py asks this module for a summary of what changed in the world
since the previous summary: the day and season, structures built or lost, deaths, what the team is
low on, what is coming (hounds, the next season), and what each player is carrying.

It reads the server's own save snapshots from the host (plain Lua text under data/saves/...), so no
game mod is needed and nothing secret is involved: only display names and item names are posted.
Structure and item names come from the installed game (data/game/.../scripts.zip), so they stay
right after game updates.

    digest.py --from-oldest      dry run: summarise the oldest kept snapshot -> the newest one
    digest.py --overview         everything since Day 1 (uses the backups, the game keeps only 10 saves)
"""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
CLUSTER = os.path.join(HERE, "data/saves/DoNotStarveTogether/Cluster_1")
SCRIPTS_ZIP = os.path.join(HERE, "data/game/data/databundles/scripts.zip")
STATE_FILE = os.path.join(HERE, "digest_state.json")
CONTAINER = "dst"
SHARDS = ("Master", "Caves")
DAY_SECONDS = 480  # 16 segments of 30 s; the default day length

# "name=minimum" pairs; the digest warns when the team (chests + backpacks) holds less than that.
# "seeds" matches every kind of seed. Override with ESSENTIALS= in notify.env (empty = no warnings).
DEFAULT_ESSENTIALS = ("log=40,rocks=30,flint=15,cutgrass=30,twigs=30,charcoal=20,nitre=10,"
                      "goldnugget=10,rope=10,boards=10,cutstone=10,carrot=10,seeds=10")
NEXT_SEASON = {"autumn": "winter", "winter": "spring", "spring": "summer", "summer": "autumn"}
TEMPORARY = {"campfire", "coldfire"}  # burn out by themselves; not worth reporting
EXTRA_STRUCTURES = re.compile(r"^(?:wall_(?!.*_item$)\w+|fence|fence_gate)$")  # placed by deploying
THREATS = {"deerclops", "bearger", "malbatross", "moose"}  # hounds sit at their mounds all game: see hounds_in
STORAGE_SKIP = {"cookpot", "portablecookpot", "portablespicer"}  # hold ingredients, not stock
CAMP = re.compile(r"^(?:researchlab\d?|cookpot|firepit|tent|siestahut)$")  # things only players put up
STOCK_RADIUS = 150  # world units (a tile is 4); chests farther than this from the camp are not "ours"

LOCK = threading.Lock()


# -- reading Lua tables -------------------------------------------------------------------------
_TOKEN = re.compile(r"""\s*(?:
    (?P<num>-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|-?(?:inf|nan)\b)
  | (?P<str>"(?:[^"\\]|\\.)*")
  | (?P<word>[A-Za-z_]\w*)
  | (?P<sym>[{}\[\]=,;])
)""", re.X | re.S)
_ESCAPE = re.compile(r"\\(?:(\d{1,3})|(.))", re.S)


def _unescape(s):
    if "\\" not in s:
        return s
    return _ESCAPE.sub(lambda m: chr(int(m.group(1))) if m.group(1)
                       else {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(2), m.group(2)), s)


def _value(text, pos):
    m = _TOKEN.match(text, pos)
    if not m:
        raise ValueError(f"unreadable Lua at offset {pos}")
    kind, tok = m.lastgroup, m.group(m.lastgroup)
    if kind == "sym" and tok == "{":
        return _table(text, m.end())
    if kind == "num":
        try:
            return int(tok), m.end()
        except ValueError:
            return float(tok), m.end()
    if kind == "str":
        return _unescape(tok[1:-1]), m.end()
    if kind == "word":
        return {"true": True, "false": False, "nil": None}.get(tok, tok), m.end()
    raise ValueError(f"unexpected {tok!r} at offset {pos}")


def _table(text, pos):
    out, idx = {}, 1
    while True:
        m = _TOKEN.match(text, pos)
        if not m:
            raise ValueError(f"unreadable Lua at offset {pos}")
        kind, tok = m.lastgroup, m.group(m.lastgroup)
        if kind == "sym" and tok == "}":
            return out, m.end()
        if kind == "sym" and tok in ",;":
            pos = m.end()
            continue
        if kind == "sym" and tok == "[":
            key, pos = _value(text, m.end())
            m = _TOKEN.match(text, pos)
            m2 = _TOKEN.match(text, m.end())  # "]" then "="
            val, pos = _value(text, m2.end())
            out[key] = val
            continue
        if kind == "word":
            nxt = _TOKEN.match(text, m.end())
            if nxt and nxt.lastgroup == "sym" and nxt.group("sym") == "=":
                out[tok], pos = _value(text, nxt.end())
                continue
        val, pos = _value(text, pos)
        out[idx] = val
        idx += 1


def parse_after(text, marker):
    """Parse the Lua table that starts at the first `marker` in text (marker ends just before '{')."""
    i = text.find(marker)
    if i < 0:
        raise ValueError("table not found")
    return _value(text, text.index("{", i))[0]


def find_table(text, key):
    """The table assigned to `key=` somewhere in text (first one), or {}."""
    m = re.search(r"\b" + re.escape(key) + r"=\{", text)
    if not m:
        return {}
    try:
        return _value(text, m.end() - 1)[0]
    except ValueError:
        return {}


# -- game data (names and which prefabs are player-built structures) ----------------------------
_game = None


def game():
    global _game
    if _game is None:
        names, structures = {}, set()
        try:
            with zipfile.ZipFile(SCRIPTS_ZIP) as z:
                strings = z.read("scripts/strings.lua").decode("utf8", "replace")
                recipes = z.read("scripts/recipes.lua").decode("utf8", "replace")
        except (OSError, KeyError, zipfile.BadZipFile):
            strings = recipes = ""
        for m in re.finditer(r'^\s+([A-Z][A-Z0-9_]*)\s*=\s*"([^"\n]*)"', strings, re.M):
            names.setdefault(m.group(1).lower(), m.group(2))
        for m in re.finditer(r'Recipe2?\(\s*"(\w+)"', recipes):
            seg = recipes[m.start():m.start() + 700].split("\n\n")[0]
            p = re.search(r'placer\s*=\s*"(\w+)"', seg)
            if p:
                structures.add(m.group(1))
                structures.add(re.sub(r"_?placer$", "", p.group(1)))
        _game = {"names": names, "structures": structures - TEMPORARY}
    return _game


def pretty(prefab):
    return game()["names"].get(prefab) or prefab.replace("_", " ").title()


def is_event_decoration(prefab, ent):
    """The game's seasonal events spawn decorations after a world starts (the Halloween mannequin in a
    doll costume next to a pumpkin lantern); they are scenery, not something the group built."""
    equip = (((ent.get("data") or {}).get("inventory")) or {}).get("equip") or {}
    return prefab == "sewing_mannequin" and any(
        isinstance(i, dict) and str(i.get("prefab", "")).startswith(("costume_doll", "mask_doll")) for i in equip.values())


def is_structure(prefab):
    return prefab not in TEMPORARY and (prefab in game()["structures"]
                                        or bool(EXTRA_STRUCTURES.match(prefab)))


# -- reading snapshots --------------------------------------------------------------------------
def _numbered(path):
    try:
        return sorted(int(f) for f in os.listdir(path) if f.isdigit() and os.path.isfile(os.path.join(path, f)))
    except OSError:
        return []


def session_dir(shard, cluster=None):
    """The newest session folder of a shard (a regenerated world makes a new one), or None."""
    base = os.path.join(cluster or CLUSTER, shard, "save", "session")
    best, best_time = None, -1
    try:
        for d in os.listdir(base):
            p = os.path.join(base, d)
            if os.path.isdir(p):
                t = max((os.path.getmtime(os.path.join(p, f)) for f in os.listdir(p)), default=0)
                if t > best_time:
                    best, best_time = p, t
    except OSError:
        return None
    return best


def newest_number(shard):
    p = session_dir(shard)
    n = _numbered(p) if p else []
    return n[-1] if n else 0


def read_lua_file(path):
    with open(path, "rb") as f:
        raw = f.read()
    i = raw.find(b"return {")
    if i < 0:
        raise ValueError("no table in " + path)
    return _value(raw[i:].decode("utf8", "replace"), len("return "))[0]


def add_items(items, into):
    """Count prefab -> quantity in an items table, including backpacks and other nested containers."""
    for it in (items or {}).values():
        if not isinstance(it, dict) or not it.get("prefab"):
            continue
        data = it.get("data") or {}
        into[it["prefab"]] += int((data.get("stackable") or {}).get("stack", 1) or 1)
        add_items((data.get("container") or {}).get("items"), into)


def take_shard(shard, which="latest", cluster=None):
    """Summarise one shard's newest (or oldest kept) snapshot. None if it has none."""
    sdir = session_dir(shard, cluster)
    nums = _numbered(sdir) if sdir else []
    if not nums:
        return None
    n = nums[-1] if which == "latest" else nums[0]
    wpath = os.path.join(sdir, "%010d" % n)
    with open(wpath, encoding="utf-8", errors="replace") as f:
        text = f.read()
    out = {"shard": shard, "session": os.path.basename(sdir), "n": n, "mtime": os.path.getmtime(wpath),
           "structs": {}, "stock": {}, "threats": {}, "players": {}}
    try:
        meta = read_lua_file(wpath + ".meta")
        clock, seasons = meta.get("clock") or {}, meta.get("seasons") or {}
        out.update(day=int(clock.get("cycles", 0)) + 1, phase=clock.get("phase"),
                   season=seasons.get("season"), season_left=seasons.get("remainingdaysinseason"))
    except (OSError, ValueError):
        pass

    storages = []  # (x, z, items): only the ones near the camp count as the team's stock, see below
    for m in re.finditer(r'tablefunctions\["ents_(\w+)_fn"\] = function\(\)\nreturn ', text):
        prefab = m.group(1)
        built, threat = is_structure(prefab), prefab in THREATS
        if not (built or threat):
            continue
        try:
            ents = _value(text, m.end())[0]
        except ValueError:
            continue
        for e in ents.values():
            if built and is_event_decoration(prefab, e):
                continue
            if threat:
                out["threats"][prefab] = out["threats"].get(prefab, 0) + 1
                continue
            key = "%s|%s|%.1f|%.1f" % (shard, prefab, e.get("x", 0), e.get("z", 0))
            out["structs"][key] = prefab
            if prefab not in STORAGE_SKIP:
                items = Counter()
                add_items((((e.get("data") or {}).get("container")) or {}).get("items"), items)
                if items:
                    storages.append((e.get("x", 0), e.get("z", 0), items))

    hounded = find_table(text, "hounded")
    if hounded.get("attackplanned") and isinstance(hounded.get("timetoattack"), (int, float)):
        out["hounds_in"] = hounded["timetoattack"]
        out["hounds_warning"] = bool(hounded.get("warning"))
    out["warn"] = [k for k in ("deerclopsspawner", "beargerspawner") if find_table(text, k).get("warning")]

    for d in os.listdir(sdir):  # one folder per player
        pdir = os.path.join(sdir, d)
        pn = _numbered(pdir) if os.path.isdir(pdir) else []
        if not pn:
            continue
        try:
            ppath = os.path.join(pdir, "%010d" % (pn[-1] if which == "latest" else pn[0]))
            pdata = read_lua_file(ppath)
            char = (read_lua_file(ppath + ".meta").get("character")) or pdata.get("prefab")
        except (OSError, ValueError):
            continue
        items, data = Counter(), pdata.get("data") or {}
        inv = data.get("inventory") or {}
        add_items(inv.get("items"), items)
        add_items(inv.get("equip"), items)
        out["players"][char] = {"items": dict(items), "mtime": os.path.getmtime(ppath),
                                "x": pdata.get("x"), "z": pdata.get("z")}

    # World generation scatters loot chests everywhere; the team's stock is what sits near its camp
    # (science machine, crock pot, fire pit, tent), or near the players if there is no camp yet.
    camp = [tuple(map(float, k.split("|")[2:])) for k, p in out["structs"].items() if CAMP.match(p)]
    camp = camp or [(p["x"], p["z"]) for p in out["players"].values() if p.get("x") is not None]
    stock = Counter()
    for x, z, items in storages:
        if any(math.hypot(x - cx, z - cz) <= STOCK_RADIUS for cx, cz in camp):
            stock.update(items)
    out["stock"] = dict(stock)
    return out


def take(which="latest", roots=None):
    """Summarise the world: the Master clock plus every shard's structures, stock and players.
    roots maps a shard to another cluster folder to read it from (used for Day 1, see overview)."""
    shards = [s for s in (take_shard(sh, which, (roots or {}).get(sh)) for sh in SHARDS) if s]
    if not shards or shards[0]["shard"] != "Master":
        return None
    master = shards[0]
    snap = {"session": master["session"], "taken": time.time(), "day": master.get("day"),
            "season": master.get("season"), "season_left": master.get("season_left"),
            "hounds_in": master.get("hounds_in"), "hounds_warning": master.get("hounds_warning"),
            "warn": [], "structs": {}, "stock": Counter(), "threats": Counter(), "players": {}}
    for s in shards:
        snap["warn"] += s.get("warn", [])
        snap["structs"].update(s["structs"])
        snap["stock"].update(s["stock"])
        snap["threats"].update(s["threats"])
        for char, p in s["players"].items():  # a player's newest file lives in the shard they left from
            if char not in snap["players"] or p["mtime"] > snap["players"][char]["mtime"]:
                snap["players"][char] = p
    snap["stock"], snap["threats"] = dict(snap["stock"]), dict(snap["threats"])
    return snap


# -- state, saving, and the digest itself -------------------------------------------------------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


STATE_LOCK = threading.Lock()


def update_state(**changes):
    with STATE_LOCK:
        state = load_state()
        state.update(changes)
        save_state(state)


def remember_names(new):
    """character prefab -> display name, learned from the log; kept so rejoining players stay labelled."""
    with STATE_LOCK:
        state = load_state()
        names = state.get("names", {})
        if any(names.get(k) != v for k, v in new.items()):
            names.update(new)
            state["names"] = names
            save_state(state)


def ensure_baseline(dry_run=False):
    """Called when a session starts: remember how the world looks, unless we already know it
    (the previous digest saved its end state, which is exactly this session's start)."""
    with LOCK:
        base = load_state().get("baseline")
        cur = take()
        if cur and (not base or base.get("session") != cur["session"]) and not dry_run:
            update_state(baseline=cur)


def request_save():
    """Ask each running shard to save now (the server only snapshots at the start of each day), and
    wait for the new snapshot. Same console pipe as backup.sh. Best effort: carries on after 25 s."""
    before = {s: newest_number(s) for s in SHARDS if session_dir(s)}
    for s in before:
        cmd = f"[ -p /tmp/{s}.console ] && echo 'c_save()' > /tmp/{s}.console"
        try:
            subprocess.run(["timeout", "5", "docker", "exec", CONTAINER, "sh", "-c", cmd],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    deadline = time.time() + 25
    while time.time() < deadline:
        if all(newest_number(s) > n for s, n in before.items()):
            break
        time.sleep(1)
    time.sleep(1)  # let the .meta files land


def parse_essentials(spec):
    out = []
    for part in (DEFAULT_ESSENTIALS if spec is None else spec).split(","):
        if "=" in part:
            name, _, minimum = part.partition("=")
            try:
                out.append((name.strip(), int(minimum)))
            except ValueError:
                pass
    return out


def amount(stock, name):
    if name == "seeds":
        return sum(v for k, v in stock.items() if k.endswith("seeds"))
    return stock.get(name, 0)


def label(name):
    return "Seeds" if name == "seeds" else pretty(name)


def join_names(names):
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else (names[0] if names else "")


def days_text(days):
    if days < 0.9:
        return "less than a day"
    d = round(days)
    return f"~{d} day{'s' if d != 1 else ''}"


def describe(counter):
    return ", ".join(f"{pretty(p)} ×{n}" if n > 1 else pretty(p) for p, n in
                     sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])))


def diff_structs(cur, base):
    """(new, gone): structures only in cur / only in base. A structure of the same kind that merely
    moved a little (a freshly generated world settles positions on its first save) is not new or gone."""
    new = {k: p for k, p in cur.items() if k not in base}
    gone = {k: p for k, p in base.items() if k not in cur}
    buckets = {}
    for k in gone:
        shard, prefab, x, z = k.split("|")
        buckets.setdefault((shard, prefab, int(float(x) // 3), int(float(z) // 3)), []).append(k)
    for k in list(new):
        shard, prefab, x, z = k.split("|")
        x, z = float(x), float(z)
        match = None
        for bx in (int(x // 3) - 1, int(x // 3), int(x // 3) + 1):
            for bz in (int(z // 3) - 1, int(z // 3), int(z // 3) + 1):
                for g in buckets.get((shard, prefab, bx, bz), []):
                    gx, gz = (float(v) for v in g.split("|")[2:])
                    if math.hypot(gx - x, gz - z) <= 2.5:
                        match = (g, (shard, prefab, bx, bz))
                        break
                if match:
                    break
            if match:
                break
        if match:
            buckets[match[1]].remove(match[0])
            del new[k]
            del gone[match[0]]
    return new, gone


def compose(cur, base, players, deaths, names, minutes, essentials, since=None, title=None):
    same = bool(base) and base.get("session") == cur["session"]
    lines = []
    head = title or "🌙 Session summary"
    if players:
        head += f" · {join_names(players)}"
    if minutes:
        head += f" · {minutes} min"
    lines.append(head)

    day = f"Day {cur['day']}" if cur.get("day") else "Day ?"
    if same and base.get("day") and cur.get("day") and cur["day"] > base["day"]:
        day = f"Day {base['day']} → {cur['day']}"
    if cur.get("season"):
        day += f" · {cur['season'].title()}"
    lines.append("📅 " + day)
    if base and not same:
        lines.append("🌍 The world was regenerated since the last summary; comparing from scratch.")

    built, lost = Counter(), Counter()
    if same:
        new, gone = diff_structs(cur["structs"], base["structs"])
        for k, p in new.items():
            if not EXTRA_STRUCTURES.match(p):
                built[(k.split("|")[0], p)] += 1
        for k, p in gone.items():
            if not EXTRA_STRUCTURES.match(p):
                lost[(k.split("|")[0], p)] += 1
        # Walls come in hundreds and a fresh world shuffles some of them: only the net change means anything.
        have, had = Counter(), Counter()
        for src, tally in ((cur["structs"], have), (base["structs"], had)):
            for k, p in src.items():
                if EXTRA_STRUCTURES.match(p):
                    tally[(k.split("|")[0], p)] += 1
        for key in set(have) | set(had):
            delta = have[key] - had[key]
            if delta:
                (built if delta > 0 else lost)[key] += abs(delta)

    def structure_line(counter):
        flat = Counter()
        for (shard, p), n in counter.items():
            flat[p + ("" if shard == "Master" else " (Caves)")] += n
        parts = [f"{pretty(p.split(' (')[0])}{' (Caves)' if '(Caves)' in p else ''}{f' ×{n}' if n > 1 else ''}"
                 for p, n in sorted(flat.items(), key=lambda kv: (-kv[1], kv[0]))]
        return ", ".join(parts)

    if built:
        lines.append("🏗 Built: " + structure_line(built))
    if lost:
        lines.append("💥 Lost: " + structure_line(lost))
    for _, kind, text in deaths[:6]:
        lines.append(("💀 " if kind == "Death" else "✨ ") + text[:160])

    if cur["threats"]:
        lines.append("⚔️ Out there now: " + describe(Counter(cur["threats"])))

    team = Counter(cur["stock"])
    for p in cur["players"].values():
        team.update(p["items"])
    base_team = Counter()
    if same:
        base_team.update(base["stock"])
        for p in base["players"].values():
            base_team.update(p["items"])
    low, have = [], []
    for name, minimum in essentials:
        n, was = amount(team, name), amount(base_team, name)
        delta = f" ({n - was:+d})" if same and n != was else ""
        (low if n < minimum else have).append(f"{label(name)} {n}{'/' + str(minimum) if n < minimum else ''}{delta}")
    if low:
        lines.append("⚠️ Running low (chests + backpacks): " + ", ".join(low))
    if have:
        lines.append("📦 Stocked: " + ", ".join(have))

    soon = []
    if cur.get("hounds_in") is not None:
        soon.append("hounds attack now" if cur.get("hounds_warning")
                    else f"hounds in {days_text(cur['hounds_in'] / DAY_SECONDS)}")
    soon += [f"{pretty(k.replace('spawner', ''))} warning" for k in cur["warn"]]
    nxt, left = NEXT_SEASON.get(cur.get("season") or ""), cur.get("season_left")
    if nxt and left is not None:
        soon.append(f"{nxt} in {left} day{'s' if left != 1 else ''}")
    if soon:
        lines.append("⏰ Ahead: " + ", ".join(soon))

    # Who was in this session: a player's file is rewritten when they leave, so anything saved since the
    # session began is theirs. (Matching names to characters from the log alone fails for anyone who
    # rejoined without choosing a character again.)
    mine = {c: p for c, p in cur["players"].items() if since is None or p["mtime"] >= since - 60}
    for char, p in sorted(mine.items()):
        who = names.get(char)
        if not who and len(players) == 1 and len(mine) == 1:
            who = players[0]
        shown = Counter({k: v for k, v in p["items"].items()})
        top = dict(sorted(shown.items(), key=lambda kv: (-kv[1], kv[0]))[:8])
        lines.append(f"🎒 {who or char.title()}: " + (describe(Counter(top)) or "nothing"))

    changed = (bool(built or lost or deaths) or not same or team != base_team
               or (cur.get("day") or 0) > (base.get("day") or 0))
    return "\n".join(lines)[:3900], changed


def session_digest(players, deaths, names, started, essentials=None, dry_run=False):
    """The text to post for the session that just ended, or None when nothing changed."""
    with LOCK:
        if not dry_run:
            request_save()
        cur = take()
        if not cur:
            return None
        state = load_state()
        base = state.get("baseline")
        if base and base.get("session") != cur["session"]:
            base = None
        if not base:  # no remembered start: fall back to the oldest snapshot still on disk
            base = take("oldest")
        names = {**state.get("names", {}), **names}
        minutes = max(1, round((time.time() - started) / 60)) if started else 0
        text, changed = compose(cur, base, players, deaths, names, minutes, parse_essentials(essentials), since=started)
        if not dry_run:
            update_state(baseline=cur)
        return text if changed else None


def extract_oldest(session, dest):
    """The game keeps only the last 10 saves, so Day 1 survives only in the backups. Copy the oldest
    snapshot of this world (and each player's oldest file) out of the backups into `dest`, if one
    is older than anything on disk. Returns {"Master": folder} to pass to take(), or {}."""
    live = _numbered(session_dir("Master") or "")
    best_n, best = (live[0] if live else None), None
    prefix = f"Cluster_1/Master/save/session/{session}/"
    for tgz in sorted(glob_backups(), reverse=True):
        try:
            with tarfile.open(tgz) as t:
                members = [m for m in t.getmembers() if m.isfile() and m.name.startswith(prefix)]
        except (OSError, tarfile.TarError):
            continue
        worlds = [int(m.name[len(prefix):]) for m in members if re.fullmatch(r"\d{10}", m.name[len(prefix):])]
        if worlds and (best_n is None or min(worlds) < best_n):
            best_n, best = min(worlds), (tgz, members)
    if not best:
        return {}
    tgz, members = best
    keep, per_dir = [], {}
    for m in members:
        folder, _, name = m.name.rpartition("/")
        if re.fullmatch(r"\d{10}(?:\.meta)?", name):
            per_dir.setdefault(folder, []).append(m)
    for folder, ms in per_dir.items():
        low = min(m.name.rpartition("/")[2][:10] for m in ms)
        keep += [m for m in ms if m.name.rpartition("/")[2].startswith(low)]
    with tarfile.open(tgz) as t:
        t.extractall(dest, members=keep, filter="data")
    return {"Master": os.path.join(dest, "Cluster_1")}


def glob_backups():
    folder = os.path.join(HERE, "backups")
    try:
        return [os.path.join(folder, f) for f in os.listdir(folder) if re.fullmatch(r"dst-.*\.tar\.gz", f)]
    except OSError:
        return []


def overview(names=None, essentials=None):
    """Text for a one-off "world so far" post: everything since Day 1, or the earliest save there is."""
    with LOCK, tempfile.TemporaryDirectory() as tmp:
        cur = take()
        if not cur:
            return None
        base = take("oldest", extract_oldest(cur["session"], tmp))
        names = {**load_state().get("names", {}), **(names or {})}
        return compose(cur, base, [], [], names, 0, parse_essentials(essentials), title="🌍 World so far")[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from-oldest", action="store_true", help="compare the oldest kept snapshot with the newest")
    ap.add_argument("--overview", action="store_true", help="everything since Day 1 (reads the backups)")
    ap.add_argument("--essentials", help="override the essentials list, e.g. log=40,nitre=10")
    args = ap.parse_args()
    if args.overview:
        print(overview(essentials=args.essentials) or "no world snapshot found")
        return
    cur, base = take(), take("oldest")
    if not cur:
        sys.exit("no world snapshot found under " + CLUSTER)
    print(compose(cur, base if args.from_oldest else None, [], [], {}, 0, parse_essentials(args.essentials))[0])


if __name__ == "__main__":
    main()
