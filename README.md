# dst-tailscale-server

A private **Don't Starve Together** dedicated server (Forest + Caves) for a Linux box at home,
reachable by your friends **only through Tailscale**. No router ports are opened, so it works behind CGNAT.
The game is walled off from the rest of your network.

- **World:** Relaxed play style: hunger, cold and darkness can't kill you, you respawn at the portal,
  and the world never resets. Time stops while nobody is online. Caves included, password required.
- **Mods:** Global Positions, Combined Status, Show Me (Origin).
- **Updates:** DST and the mods update on every start. There's an optional nightly backup plus an
  update restart.

## How it's isolated

| Container | Role |
|---|---|
| `dst` | The game: Master on UDP 10999, Caves on UDP 11000. No Linux capabilities, read-only root, and it sees only `data/`. |
| `dst-net` | Holds the network namespace that `dst` and `dst-ts` share, and does nothing else. Either of them can restart without cutting the other off. |
| `dst-ts` | A Tailscale node (`dst`, tag `tag:dst`) that you **share** with each friend. Friends stay in their own tailnet and see only this one machine. Your tailnet policy lets them reach only the two game ports, and the node can't connect to anything else in your tailnet. |
| `dst-fw` | A host firewall keeper. The game's Docker network can't open connections to the host, your LAN, other containers, or your home IPv6 prefix. It follows the prefix when your ISP changes it. Only Tailscale's own encrypted packets (UDP 41641) may reach LAN devices, so your own PCs get a direct path. |

DST has no IPv6 support, and Cloudflare Tunnel's public hostnames carry only web (HTTP) traffic,
so a Tailscale node share is the simplest private path for friends.

## Set up (once per machine)

You need: a Linux host with Docker and the Compose plugin, your user in the `docker` group,
a Tailscale account, and a Klei account that owns DST.

1. **Tailscale policy.** Merge [`tailscale-policy.example.hujson`](tailscale-policy.example.hujson)
   into your tailnet policy (admin console → Access controls). It adds `tag:dst` and replaces
   the default allow-all rule. Your own devices keep full access to each other.
2. **Klei token.** accounts.klei.com → Games → Don't Starve Together → Game Servers → Add New Server.
3. **Run setup** on the server:

   ```bash
   git clone https://github.com/Kumara-Krishnan/dst-tailscale-server.git ~/services/dst
   cd ~/services/dst && ./setup.sh
   ```

   It asks for the LAN interface, server name, password and token. It then builds and starts
   everything, prints a Tailscale sign-in link for the game node (click **Connect**), and waits
   until both worlds are up. Re-running it is safe.

   To move an existing world to a new machine, use `./setup.sh --restore dst-YYYYMMDD-HHMM.tar.gz`
   (a file from `./dst backup` or `backup.sh`).

4. **Optional:** add the two cron lines that setup prints, for a nightly backup and update restart.
   Setup adds the every-minute `watchdog.sh` itself.
5. **BIOS:** set the power-loss option (often **After Power Failure**) to **Power On** or
   **Last State**, so the machine boots by itself when power returns.

## Power cuts and network drops

- **Power returns:** the BIOS boots the machine, Docker starts the containers, and `watchdog.sh`
  starts any that Docker gave up on (for example, because they started in the wrong order). Tested by
  starting the containers in the wrong order: everything was back within about a minute.
- **A container crashes or restarts:** Docker restarts it. If the game or Tailscale ends up cut off
  from its network, the watchdog restarts it within a minute.
- **Internet or Wi-Fi drops:** everything keeps running. Tailscale reconnects by itself, and friends
  rejoin from History. If the ISP changes your IPv6 prefix, the firewall keeper picks up the new one
  within 30 seconds.
- **Progress that can be lost:** DST saves at the start of each in-game day, so a power cut loses at
  most the current day. It also keeps 10 snapshots, and `backup.sh` runs nightly if you added its
  cron line.
- **After an unclean stop** (power cut or network cut), Klei keeps the old listing for about 9 minutes,
  and the Caves connect once it clears (see Known issues).

## Inviting a friend

1. They install Tailscale and sign in with **their own** account. If they already use Tailscale,
   nothing changes for them.
2. Tailscale admin console → **Machines** → `dst` → **⋯** → **Share…**. Send each friend their own link.
3. Once they accept, `dst` appears in their Tailscale app. In DST, at the main menu, they press
   **`~`** and type:

   ```
   c_connect("<dst's Tailscale IP>", 10999, "<server password>")
   ```

   After the first join, it's under **Browse Games → History**. Your own devices join the same way.
   To remove a friend, revoke their share.

## Managing it from your computer

Copy [`dst`](dst) to any machine that can SSH to the server:

```bash
DST_HOST=my-server ./dst status
```

The commands are `start`, `stop`, `restart`, `update`, `logs [Caves]`, `players`, `backup`
and `backups`. `./dst console 'c_announce("hello")'` runs a console command.

`DST_HOST` (required) is the server's SSH host. To avoid typing it each time, put
`DST_HOST=my-server` in a `.dst-local` file next to the script; git ignores that file.
`DST_DIR` defaults to `~/services/dst`.
`./dst backup` also copies the backup to `~/Backups/dst`.

## Join and leave notifications (optional)

`notify.py` posts a Telegram message when someone joins or leaves, so friends can see when someone is online and hop in:

```
🟢 Alice joined - 2 online: Bob, Alice
🔴 Bob left - 1 online: Alice
```

1. Create a bot with @BotFather and add it to your group (or to a channel, as an admin allowed to post).
2. `cp notify.env.example notify.env` and fill in `TG_BOT_TOKEN` and `TG_CHAT_ID`. The comments in the file say how to find the chat id. **Never commit `notify.env`**; it is gitignored.
3. `./install-notify.sh` installs and starts it as the systemd user service `dst-notify` (it also creates `notify.env` for you if missing).

It reads the game's log from the host, so the bot token never enters the game container. Until `notify.env` has both values it only logs what it would send. "Left" messages are held back 45 s so a quick reconnect posts nothing. Only display names are posted, never IPs, Steam IDs or the server password. Logs: `journalctl --user -u dst-notify -f`.

### End-of-session summary

When the last player leaves, the notifier saves the world (`c_save()`, the same console pipe `backup.sh` uses) and posts what changed since the previous summary. It posts nothing if nothing changed.

```
🌙 Session summary · Alice · 49 min
📅 Day 6 → 11 · Autumn
🏗 Built: Chest ×2, Crock Pot, Science Machine
💀 Alice was killed by Hound.
⚠️ Running low (chests + backpacks): Charcoal 0/20, Nitre 2/10, Seeds 0/10
📦 Stocked: Log 48 (+35)
⏰ Ahead: hounds in ~5 days, winter in 15 days
🎒 Alice: Log ×28, Carrot ×3, Pickaxe ×2, ...
```

It reads the server's own save files on the host (no game mod). "Built" compares structures with the world as it was at the previous summary, so it doesn't say who built what; seasonal event decorations are ignored. "Running low" counts chests near the camp (science machine, crock pot, fire pit, tent) plus what players carry; world-generated loot chests don't count. Turn it off with `DIGEST=0` and tune the "low" thresholds with `ESSENTIALS=` in `notify.env`.

To post one summary of everything since Day 1 (the game keeps only 10 saves, so this reads the nightly backups for the early ones): `python3 notify.py --overview` (add `--dry-run` to just print it). `python3 digest.py --from-oldest` previews a summary without posting.

## Files

| Path | What |
|---|---|
| `setup.sh` | One-shot installer (idempotent). |
| `compose.yaml`, `Dockerfile`, `Dockerfile.fw` | The four containers. |
| `run.sh` | Game entrypoint: update DST, pre-download mods, run both shards, clean shutdown. |
| `fw.sh` | Host firewall keeper. |
| `backup.sh` | Save and back up the world; keeps the newest 14 in `backups/`. |
| `watchdog.sh` | Run from cron every minute; restarts containers that Docker gave up on or that lost their network. Logs to `backups/watchdog.log`. |
| `notify.py`, `notify.env.example`, `install-notify.sh` | Optional Telegram "joined / left" notifier and its installer (see below). `notify.env` holds your bot token and is gitignored. |
| `digest.py` | The notifier's end-of-session world summary. Writes `digest_state.json` (gitignored) to remember how the world looked. |
| `templates/*/worldgenoverride.lua` | Per-shard world settings. The file **must** be named `worldgenoverride.lua`; DST silently ignores other names. |
| `templates/` | Default `cluster.ini`, shard `server.ini`, world presets and mod lists for a new world. |
| `config/dedicated_server_mods_setup.lua` | Workshop mods to download. |
| `.env` (made by setup) | Interface, Docker subnets, Tailscale name/tag. |
| `data/` (not in git) | Game install, worlds, Klei token, Tailscale node key. |

The live settings for a running world are in `data/saves/DoNotStarveTogether/Cluster_1/`.
To change mods, edit `config/dedicated_server_mods_setup.lua` and both `*/modoverrides.lua` files
there, then run `./dst restart`.

## Known issues

- **Insight** is left out: its Workshop build is missing `anim/insight_range_indicator.zip`, and
  world generation exits with status 6.
- If the server is killed without a clean shutdown, Klei keeps the old listing for about 9 minutes
  (`E_ROWID_EXIST` in the log), and the Caves wait for it to clear. Use `./dst stop` or `restart`.
- Valve's old `steamcdn-media.akamaihd.net` host no longer resolves, so the image uses `cdn.steamstatic.com`.

## License

[MIT](LICENSE). Don't Starve Together and its Workshop mods belong to Klei Entertainment
and to the mod authors. This repo contains no game files: SteamCMD downloads them at install time.
