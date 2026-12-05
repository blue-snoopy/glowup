# 💄 Glow Up

**Container upgrades with a do-over, for Docker Compose apps on Proxmox + ZFS.**

Glow Up finds every Docker Compose app in your Proxmox LXCs (and VMs), shows which ones have a new image waiting, and upgrades them with one click. Before every upgrade it takes a ZFS snapshot of the guest's disk, so if the new version misbehaves, **↶ Roll back** puts the guest back exactly as it was.

It's a web page and a command-line tool that do the same thing: every button runs a `glowup` command and shows you its output live.

![Updates](docs/updates.png)

| Confirm before anything happens | History, with versions and rollback | First-run setup |
|---|---|---|
| ![Confirm](docs/confirm.png) | ![History](docs/history.png) | ![Setup](docs/setup.png) |

## What it does

- **Finds your apps by itself:** every `docker compose` project in every running LXC on your Proxmox nodes. In a cluster, point it at one node and it finds the rest.
- **Shows what's waiting**, with the version change when the image publishes one (`6.4.4 → 7.0.3`).
- **Flags the risky ones:** **MAJOR** when the first version number goes up, **PROTECTED** for apps with a database and for core apps (reverse proxy, login, DNS, password manager…). "Upgrade routine" skips both; protected apps ask for an extra confirmation.
- **Snapshot first, then upgrade:** ZFS snapshot of the guest's disk, pull, recreate, then wait until the containers are running (and healthy, if they have a health check). If they don't come up, it says so and the snapshot is there for a rollback.
- **Rolls back** a guest to the snapshot taken before its last upgrade. It handles Proxmox HA (asks HA to stop the guest instead of fighting it) and ZFS replication (clears the stale replica so the next sync is a full one).
- **History:** every upgrade, failure and rollback, from the page and the command line, with versions before and after.
- **Keeps the list fresh:** checks in the background every few hours, and again when you open the page if the list is stale. Checks only pull images; nothing restarts until you click.
- **Optional ntfy notification** when updates are waiting (`glowup --notify` from cron).

## Requirements

- **Proxmox VE** (tested on 9.x), with the guests' disks on **ZFS** storage (`zfspool`, e.g. `local-zfs`). Guests on other storage are listed, but not upgraded, because they can't be snapshotted.
- Apps run with **Docker Compose** inside **LXCs** (reached with `pct exec`, nothing to install in them) or **VMs** (reached over ssh; single-disk VMs only).
- **Root SSH access** from Glow Up to your Proxmox nodes. Glow Up creates a key for you.

## Quick start

```yaml
services:
  glowup:
    image: ghcr.io/blue-snoopy/glowup:latest
    container_name: glowup
    volumes:
      - ./config:/config
    ports:
      - 8114:8114
    environment:
      - TZ=America/New_York
      - GLOWUP_USERNAME=admin
      - GLOWUP_PASSWORD=change-me
    restart: unless-stopped
```

```sh
docker compose up -d
```

Run it anywhere that can reach your Proxmox nodes: a small LXC, a VM, a Raspberry Pi. Images are built for `linux/amd64` and `linux/arm64`.

Open `http://<host>:8114`. The **Setup** page walks you through it:

1. **Add Glow Up's SSH key to your Proxmox hosts.** The page shows the line to paste into a node's shell. In a cluster, `/root/.ssh/authorized_keys` is shared between nodes, so once is enough.
2. **Create `config/config.toml`** with at least your hosts:
   ```toml
   [proxmox]
   hosts = ["192.168.1.10"]
   ```
3. **Click Test connection.** When everything shows ✓, go to Updates and click **Check for updates**.

## ⚠ Security: read this first

Glow Up holds an SSH key with **root access to your Proxmox hosts**, and anyone who can use the page can restart and roll back your containers. So:

- **Always put it behind a login.** Either set `GLOWUP_USERNAME` / `GLOWUP_PASSWORD` (basic auth), or put it behind a reverse proxy that handles login (Authelia, Authentik, Tinyauth, Cloudflare Access…) and use `allow_ips` so only the proxy can reach it. The page shows a warning while neither is set.
- **Never expose it to the internet** without that login. Keep it on your LAN or VPN.
- **Protect the key.** It lives in `config/ssh/`. Back it up like a password, and remove it from `authorized_keys` if you stop using Glow Up.
- Glow Up only runs the commands it needs (`pct`, `qm`, `zfs`, `pvesh`, `pvesr`, `ha-manager`, `docker compose`), but root is root. Read the code if you want to be sure: it's one Python file, `glowup.py`.

## Configuration

Everything is in `config/config.toml`; see [`config.example.toml`](config.example.toml) for every option with comments. Changes apply without a restart.

| Section | What's there |
|---|---|
| `[proxmox]` | `hosts` (ssh name or IP), `discover_cluster` (find the other nodes, default on) |
| `[ssh]` | `user` (default `root`), `key` (command line only) |
| `[[vm]]` | one block per VM that runs Docker Compose: `ssh`, `vmid`, optional `name` |
| `[apps]` | `protected` (replaces the default list), `skip`, `database_images` |
| `[snapshots]` | `keep`: pre-upgrade snapshots kept per guest (default 3) |
| `[notify]` | `ntfy_url`, `ntfy_token`, `page_url` |
| `[web]` | `check_every_hours` (default 6, 0 = off), `allow_ips`, `username`, `password` |

Environment variables (all optional):

| Variable | Default | Purpose |
|---|---|---|
| `GLOWUP_USERNAME`, `GLOWUP_PASSWORD` | | Login for the page (overrides `[web]`) |
| `GLOWUP_ALLOW_IPS` | | Comma-separated addresses allowed to open the page |
| `GLOWUP_NTFY_TOKEN` | | ntfy access token |
| `GLOWUP_PORT` | `8114` | Port inside the container |
| `TZ` | `UTC` | Time zone for history and snapshot names |

## Command line

The container includes the same tool:

```sh
docker exec glowup glowup                 # what's waiting (pulls images, restarts nothing)
docker exec glowup glowup radarr sonarr   # upgrade these
docker exec glowup glowup safe            # upgrade everything that isn't protected
docker exec glowup glowup rollback radarr # restore the last pre-upgrade snapshot
docker exec glowup glowup apps            # where every app lives
docker exec glowup glowup doctor          # check the connection and settings
```

A daily notification from the host's cron:

```cron
45 7 * * * docker exec glowup glowup --notify
```

You can also run `glowup.py` directly on any Linux machine with Python 3.11+ and an ssh client; it reads `~/.config/glowup/config.toml` and keeps its files in `~/.local/state/glowup`.

## How it works

**Check:** for each app, in its guest, `docker compose pull` the running services, then compare the image each container runs with the newest one pulled. Nothing is recreated.

**Upgrade:**
1. `zfs snapshot` of the guest's disk (`upg_<date>_<time>_<app>`); older ones beyond `keep` are removed.
2. `docker compose pull` + `up -d` for the services that were running (stopped services stay stopped).
3. Wait up to 3 minutes for them to be running and healthy, then prune old images.

**Roll back:**
1. Stop the guest (through HA if it's HA-managed).
2. `zfs rollback -r` to the last `upg_` snapshot. **This rolls back every app in that guest**, not only the one you picked; the page tells you which others are affected before you confirm.
3. If the guest is replicated, delete the now-stale replica so replication does a fresh full sync.
4. Start the guest.

**What a snapshot doesn't cover:** bind mounts, NFS/SMB shares and other storage outside the guest's own disk. If an app keeps its database on a bind mount and the new version migrates it, rolling back the container won't undo the migration. That's why apps with databases are protected: read the release notes, and back up first.

## Development

```sh
pip install -r requirements.txt
GLOWUP_CONFIG=./config/config.toml GLOWUP_DATA=./config uvicorn web.app:app --reload --port 8114
```

`glowup.py` is the tool (no dependencies beyond Python and ssh). `web/app.py` is the FastAPI backend that runs it; `web/static/index.html` is the whole page, no build step.

## License

Glow Up is free software, licensed under the [GNU General Public License v3.0](LICENSE). You can use, study, share and change it; if you distribute a modified version, it must be under the same license.

## Disclaimer

Glow Up is provided as-is, without warranty of any kind. It runs commands as root on your Proxmox hosts, stops and restarts guests, and rolls back disks. **You are responsible for your own backups.** Snapshots are not backups: they live on the same pool as the data. Test it on something unimportant first.

Glow Up is not affiliated with Proxmox Server Solutions GmbH or Docker, Inc.
